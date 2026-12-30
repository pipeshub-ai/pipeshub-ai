"""The GitHub connector's git mode: listing and content of a code repository from git smart HTTP.

``GitSync`` is what ``ReposSync`` asks first. Each entry point answers ``None`` when git mode is not available (the
kill switch ``GITHUB_FULL_SYNC_CONTENT_SOURCE=api``, a failed startup probe, a listing that git could not produce), and
the caller then runs the per-file REST path it always had. A full sync here:

1. refreshes the tree-only listing repository (one shallow fetch, ``refs/pipeshub/synced`` as negotiation tip) and
   streams ``ls-tree`` into the run's ``RepoIndex``; folders are persisted as they stream;
2. pages the stored records into the index, classifies every kept entry with the processor's own publish rule, and
   persists what needs no content at once;
3. prices the remaining held blobs (cost rule): git when sooner and cheaper than one REST call per blob, else the records are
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
import dataclasses
import hashlib
import ipaddress
import itertools
import logging
import math
import os
import re
import time
import uuid
from collections import Counter, deque
from contextvars import ContextVar, copy_context
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final, Literal
from urllib.parse import urlsplit

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.base.content_cache import layout, learned, lifecycle
from app.connectors.core.base.content_cache import owner as owner_mod
from app.connectors.core.base.content_cache.access import (
    CacheAccess,
    Lease,
    access_stamp,
)
from app.connectors.core.base.content_cache.content_fetch import ContentCache, GitRemote
from app.connectors.core.base.content_cache.git_host import (
    GitHost,
    GitHubHost,
    is_forbidden_or_missing,
    is_unauthorized,
)
from app.connectors.core.base.content_cache.git_spawn import is_sha
from app.connectors.core.base.content_cache.owner import HeartbeatWatcher
from app.connectors.core.base.content_cache.probe import probe_git_mode
from app.connectors.core.base.content_cache.publish_rule import would_publish_for
from app.connectors.core.base.content_cache.repo_index import RepoIndex
from app.connectors.core.base.content_cache.rss_ledger import (
    FittedRss,
    RssLedger,
    RssModel,
)
from app.connectors.core.base.content_cache.size_budget import (
    BOOTSTRAP_P99,
    MAX_WANTS,
    PLATFORM_MAX_BLOB,
    BootstrapRss,
    ChunkPlan,
    Need,
    VolumeWatch,
    chunk_floor,
    measure_budget,
)
from app.connectors.core.base.content_cache.source_choice import (
    BOOTSTRAP_GIT,
    PER_UNIT_QUANTILE,
    PRIOR_FIRST_BYTE_S,
    PRIOR_LOW_THROUGHPUT_BPS,
    SLACK,
    AccountWindow,
    AmortisedOutstanding,
    DeltaRates,
    LedgerUnavailable,
    Limits,
    ObservedRates,
    OwedLedger,
    SourceDecision,
    SourceInputs,
    choose_delta,
    choose_source,
    chunk_capacity,
    chunk_expected_bytes,
    data_deadline_s,
    fetch_limits,
    first_byte_limit_s,
    git_rates,
    kill_sample_bps,
    observe_fetch,
    use_size_walk,
    wait_or_defer,
)
from app.connectors.core.base.content_cache.tombstone import (
    Tombstones,
    default_cache_root,
    default_scratch_root,
)
from app.connectors.core.base.content_cache.types import (
    Budget,
    Decision,
    HeldBlob,
    KeptEntry,
    RepoKey,
    StopReason,
    StoredRow,
)
from app.connectors.sources.github_teams.constants import CODE_FILE_MAX_SIZE_BYTES
from app.connectors.sources.github_teams.git_history import CommitHistory
from app.connectors.sources.github_teams.git_source import (
    FetchStopped,
    GitFetchRunner,
    ListingCounts,
    ListingError,
    ListingRepo,
    StepKind,
    content_steps,
    map_diff,
    off_loop,
    stream_listing,
)
from app.connectors.sources.github_teams.models import (
    blob_external_id,
    path_from_external_id,
)
from app.connectors.sources.github_teams.prune_guard import FilterTally
from app.core.org_context import spawn_detached, spawn_in_request
from app.services.graph_db.common.record_visibility import RecordVisibility
from app.utils.error_class import log_failure
from harness_core.repos import git_cli

if TYPE_CHECKING:
    from collections.abc import (
        AsyncIterator,
        Awaitable,
        Callable,
        Iterable,
        Mapping,
        Sequence,
    )
    from pathlib import Path

    from app.connectors.core.base.content_cache.git_spawn import FetchObservation
    from app.connectors.sources.github_teams.git_source import DiffEntry
    from app.connectors.sources.github_teams.repos import ReposSync
    from app.models.entities import Record
    from app.sources.external.github.github_async import GhObject

logger = logging.getLogger(__name__)

MODE_ENV: Final = "GITHUB_FULL_SYNC_CONTENT_SOURCE"
MAX_BYTES_ENV: Final = "PIPESHUB_CONNECTOR_CACHE_MAX_BYTES"
WATCH_TICK_S: Final = 1.0
PENDING: Final = frozenset({"NOT_STARTED", "QUEUED", "IN_PROGRESS", "PAUSED"})
PRUNE_BATCH: Final = 2000
_STATUS_PAGE: Final = 500  # stored records one status read returns (pack eviction on a delta)
DELTA_BATCH: Final = 2000  # diff entries mapped at a time (a granularity of the work, not a limit on it)
# One heartbeat watcher for the whole process: a dir of another host is dead only after its counter stood still for
# several recorded ticks, so the first sighting must outlive one sweep (a watcher per sweep never reached the second).
_HEARTBEATS = HeartbeatWatcher()
DELTA_BOOTSTRAP: Final = DeltaRates(delta_per_path_s=0.02, full_listing_s=10.0, full_per_path_s=0.0002)
# The size assumed for a repository this account has never listed (replaced by the median of the ones it has).
_TERMINAL_UNKNOWN_TOTAL: Final = 100_000
# A listing's bytes over the repository's size as the API reports it (KB) until this account has shown its own: live, Chromium
# 0.28, linux 0.52, flask 1.15 B per KB; a prior like the others, replaced by what the account's listings show.
_PRIOR_LISTING_BYTES_PER_KB: Final = 2.0
_PRIOR_LISTING_BYTES_PER_UNIT: Final = 64.0  # a tree-only listing is about 35 bytes a path (linux, chromium); until one is seen
# Syncs running in which the host stalled a chunk until it was deferred, after which that repository's held files go per file.
STALLED_SYNCS_TO_REST: Final = 3
_MAX_STALL_FACTOR: Final = float(2**20)  # overflow guard only: fetch_limits bounds the effect
# The most a read waits for its blobs to be fetched from git, and the limit of that fetch, before it goes to REST: fixed, not
# learned (the sync's stall factor can grow a chunk's limits without bound), and well under the 300 s the indexing side's
# call to the stream allows.
_LOGIN_RETRY_S = 30.0  # while the account is unknown, the login is asked for again at most this often
READ_FETCH_S: Final = 60.0
# After a read fetch fails or stalls, reads of that repository go straight to REST for READ_FETCH_S x 2^(failures - 1), at
# most this long: a dead or slow host costs one bounded wait per window, not one per read. A fetch that succeeds ends it.
READ_BACKOFF_MAX_S: Final = 1800.0
# The next batch of read misses is fetched once no miss has joined it for READ_LINGER_S, or READ_LINGER_MAX_S after it began
# to gather. Each fetch adds one pack to content.git (kept until the next full sync evicts it): taken at once, the batch after
# a fetch held only the misses that came while it ran, and with a fixed pause the readers it released (their reads queue on
# the repository's cat-file server, slower as packs grow) missed again after it ended. A lone read waits READ_LINGER_S.
# content.git has no refs: a future consolidation of these packs must use ``git repack --keep-unreachable`` (a plain
# ``repack -a -d`` deletes every object).
READ_LINGER_S: Final = 0.025
READ_LINGER_MAX_S: Final = 0.15
# Failures of the host (or of our access to it) that a read fetch backs off from; anything else is local or per-blob.
_HOST_FAILURES: Final = frozenset({"stalled", "auth", "http_status", "tls", "not_found", "redirect", "transport"})
# The read fetch running in this context (set by ``_read_fetch``): its git groups are its own to beat for as long as it
# runs, not a sync run's (no run may be under way, or one may end before the read's fetch does).
_READ_OWNERS: ContextVar[_OwnerFiles | None] = ContextVar("github_git_read_owners", default=None)
# How long a measurement of the cache's footprint serves read fetches before the tree is walked again.
_FOOTPRINT_FRESH_S: Final = 5.0


class _Stalled:
    """A listing fetch was killed for silence; the limit has been raised: the same sync tries git once more."""


class _GitStopped:
    """The sync was told to stop while the incremental git path ran: neither the Compare path nor any write may follow."""


STOPPED: Final = _GitStopped()


class _Redirected:
    """A listing fetch was redirected: the repository may have been renamed."""


class _Named:
    """A repository under the name it was found renamed to; everything else is the repository's own."""

    def __init__(self, repo: GhObject, full_name: str) -> None:
        self._repo = repo
        self.full_name = full_name

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._repo, name)


class _LiveRss:
    """The memory model as the sync has it now: loading an account's saved samples replaces the fitted model."""

    def __init__(self, owner: GitSync) -> None:
        self._owner = owner

    def expected(self, objects: int, largest: int) -> int:
        return self._owner.rss.expected(objects, largest)


class _Run:
    """One repository sync's stop channel: the registry's event, the watchdog's verdict, and the groups it may kill."""

    def __init__(self, registry: lifecycle.FetchRegistry, key: RepoKey) -> None:
        self.key = key
        self._event = registry.register(key, os.getpid(), 0)
        self._registry = registry
        self.verdict: StopReason | None = None
        self.owners = _OwnerFiles()
        self.task: asyncio.Task[Any] | None = None

    def reason(self) -> StopReason | None:
        return self.verdict or self._event.reason()

    def on_spawn(self, directory: Path, pid: int) -> None:
        target = directory.parent if directory.name == "repo" else directory
        owner = lifecycle.record_group(target, pid, tick_s=WATCH_TICK_S)
        self.owners.files[layout.owner_file(target)] = owner  # a plain write: a history walk spawns from a worker thread

    def kill_groups(self) -> None:
        for owner in list(self.owners.files.values()):
            owner_mod.kill_owned_group(owner)

    def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
        self._registry.deregister(self.key)


@dataclass(slots=True)
class _ReadBatch:
    """Blobs reads missed (sha -> paths), fetched together; ``done`` answers every read that joined."""

    members: dict[str, list[str]]
    done: asyncio.Future[bool]
    joined_at: float  # loop time of the last miss that joined


class _ReadStop:
    """The stop channel of a read's fetch: the connector's delete mark, or the stop of a sync run of the same repository
    (its watchdog sees a delete as DELETING before any mark is written)."""

    def __init__(self, tombstones: Tombstones, key: RepoKey, runs: Mapping[RepoKey, _Run]) -> None:
        self._tombstones = tombstones
        self._key = key
        self._runs = runs

    def reason(self) -> StopReason | None:
        if self._tombstones.exists(self._key.org_id, self._key.connector_id):
            return StopReason.TOMBSTONE
        run = self._runs.get(self._key)
        return run.reason() if run is not None else None


class _OwnerFiles:
    """The owner files of the git groups a sync run or one read fetch started, beaten every tick until each is released. A
    beat still writing while its folder was removed put owner.json back after the removal had listed the folder: the folder
    stayed, naming this live process, and no sweep on this host removed it. ``release`` returns only once no beat is
    writing, also when its caller is cancelled (the removal follows at once)."""

    def __init__(self) -> None:
        self.files: dict[Path, owner_mod.OwnerFile] = {}
        self._lock = asyncio.Lock()

    async def beat(self) -> None:
        """One heartbeat of each held file; one whose dir is gone is dropped (its fetch ended and removed it)."""
        async with self._lock:
            for path in list(self.files):
                held = self.files.get(path)
                if held is None:
                    continue
                try:
                    written = await _uncancelled(
                        asyncio.get_running_loop().run_in_executor(None, copy_context().run, owner_mod.beat, path, held)
                    )
                except FileNotFoundError:
                    self.files.pop(path, None)
                    continue
                except OSError:
                    continue
                if path in self.files:  # released while it was written: never held again
                    self.files[path] = written

    async def beat_forever(self) -> None:
        while True:
            await asyncio.sleep(WATCH_TICK_S)
            await self.beat()

    async def release(self, path: Path) -> None:
        """No beat touches ``path`` (an owner file) once this returns: it waits for a beat in flight."""
        self.files.pop(path, None)
        await _uncancelled(spawn_in_request(self._settled(), name="github-git-owner-release"))

    async def _settled(self) -> None:
        async with self._lock:
            return


@dataclass(slots=True)
class SyncStats:
    chunks: int = 0
    rest: int = 0
    deferred: int = 0
    persisted: int = 0
    source: str = "none"


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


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
        host: GitHost | None = None,
    ) -> None:
        env = os.environ if environ is None else environ
        self.r = repos
        self.host: GitHost = host or GitHubHost(self._web_base)
        self.c: Any = repos.c  # the connector (a cycle with repos.py keeps it out of the type graph)
        self.mode = (env.get(MODE_ENV) or "auto").strip().lower()
        if self.mode not in {"auto", "git", "api"}:
            self.mode = "auto"
        self.cache_root = cache_root or default_cache_root()
        self.scratch = scratch_root or default_scratch_root(env)
        self.git_bin = git_bin or "git"
        self.ca_file = ca_file
        self._remote_for = remote_for
        raw_cap = env.get(MAX_BYTES_ENV, "").strip()
        try:
            self.cap_bytes = int(raw_cap) if raw_cap.isascii() and raw_cap.isdigit() else None  # "²" is not a byte count
        except ValueError:
            self.cap_bytes = None
        if raw_cap and self.cap_bytes is None:
            # An operator's cap that cannot be read ("10G") is not silently dropped: git mode stays off until it is fixed.
            logger.error("github.git_mode.closed reason=bad_%s", MAX_BYTES_ENV.lower())
            self.mode = "api"
        self.registry = lifecycle.FetchRegistry()
        self.tombstones = Tombstones(self.cache_root)
        self.rates = ObservedRates()
        boot = BootstrapRss()
        self._rss_bootstrap = RssModel(boot.a, boot.b, boot.c)
        self.rss = FittedRss(self._rss_bootstrap)
        self.watch = VolumeWatch()
        self._own = (0, 0)  # bytes and files of the cache tree: this process's own footprint, for the budget
        self._need = Need()
        self._learned_for: str | None = None
        self._warned_unresolved = False
        self._login_retry_at = 0.0
        self._outstanding_cache = AmortisedOutstanding(self._read_outstanding)
        self._owed_mine: dict[RepoKey, int] = {}
        self._top_folders: dict[RepoKey, int] = {}
        self._deferrals: dict[RepoKey, int] = {}
        # syncs running whose chunks were deferred for a stall (not memory, not a stop); saved with the learned rates, so a
        # rebuilt connector instance or a restart continues the count
        self._stalled_syncs: dict[RepoKey, int] = {}
        self._kill_bps: dict[str, float] = {}  # per fetch kind: the rate of the last kill, until its stall is learned
        self._retry_bps: dict[str, float] = {}  # per fetch kind: the rate its retry is priced at, until a fetch finishes
        self._held_listing: dict[RepoKey, FetchObservation] = {}
        self._last_sweep: tuple[float, float] | None = None  # (when, how long it took)
        self._synced_at: dict[RepoKey, float] = {}
        self._retrying: set[RepoKey] = set()  # repositories whose sync is in a retry: the retry is not a new sync (``_note_sync``)
        self._dead: dict[RepoKey, list[int]] = {}  # never-listed repositories whose git host was dead: [syncs still skipped, kills]
        self._size_kb: dict[RepoKey, float] = {}  # the repository's own size as the API reports it (KB), when it does
        self._stall_factor: dict[str, float] = {}  # per fetch kind: how much longer than derived after kills
        self._names: dict[int | str, str] = {}  # repository id -> the name it was found renamed to
        self._owed_migrated = False
        self._full_window = 5000
        self._runs: dict[RepoKey, _Run] = {}
        self._repos: dict[RepoKey, GhObject] = {}
        self._next_read: dict[RepoKey, _ReadBatch] = {}  # misses waiting for the read fetch in flight to end
        self._reading: dict[RepoKey, asyncio.Task[None]] = {}
        self._read_backoff: dict[RepoKey, tuple[float, int]] = {}  # (monotonic time reads may try git again, failures)
        self._closed = False
        self._own_at = float("-inf")  # monotonic time ``_own`` was measured
        self._enabled: bool | None = None
        self._content: ContentCache | None = None
        self._ledger: RssLedger | None = None
        self._last_paths: dict[RepoKey, int] = {}
        self.stats = SyncStats()
        self.history = CommitHistory(self)  # file dates for the commit-date backfill, from history.git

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
            name = self._names.get(repo.id)
            return self._remote_for(_Named(repo, name) if name and name != repo.full_name else repo)
        name = self._names.get(repo.id, repo.full_name)
        return GitRemote(self.host.url_for(name), self.c.external_client.get_token(), self.host.basic_user)

    def _web_base(self) -> str:
        base = None
        with contextlib.suppress(Exception):
            base = self.c.external_client.client.get_base_url()
        if base and "://" not in base:
            base = f"https://{base.lstrip('/')}"      # an admin's ``ghe.example.com/api/v3``: a host, not a path; never the default host
        parsed = urlsplit(base) if base else None
        host = (parsed.hostname or "").rstrip(".").lower() if parsed else ""
        if parsed and not host:
            raise ValueError("the GitHub base URL names no host")      # the token goes nowhere rather than to the default host
        if parsed and host != "api.github.com":
            if "." not in host and host != "localhost" and not _is_ip(host):
                # A single-label name (``api`` from ``/api/v3`` written without its host) can resolve through a DNS search domain to a
                # server nobody chose; the token is sent to this host, so only a name with a dot, ``localhost`` or an address is taken.
                raise ValueError(f"the GitHub base URL host {host!r} is not a fully qualified name")
            try:
                port = parsed.port
            except ValueError as exc:
                raise ValueError("the GitHub base URL has a port that is not a number") from exc
            # The host is compared as a host, not as text: ``api.github.com.example`` is another server. It is written lower-case, with no
            # trailing dot and no user information, because the token is sent to exactly this host.
            if re.fullmatch(r"api\.[^.]+\.ghe\.com", host):
                # GHE.com (data residency) serves its API from ``api.<subdomain>.ghe.com`` and git from ``<subdomain>.ghe.com``.
                # No other host is known to be the same server without its ``api.``.
                host = host.removeprefix("api.")
            shown = f"[{host}]" if ":" in host else host      # an IPv6 address is written in brackets
            netloc = f"{shown}:{port}" if port else shown
            path = (parsed.path.split("/api/")[0] if "/api/" in parsed.path else parsed.path).rstrip("/")
            return f"{parsed.scheme}://{netloc}{path}"
        return "https://github.com"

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
                self.cache_root, remote_for, git_bin=self.git_bin, ca_file=self.ca_file, ledger=self.ledger, rss=_LiveRss(self),
                on_spawn=self._spawn_hook, on_end=self._end_hook, observer=self._observe, liveness=self._chunk_limits, on_stall=self._learn_chunk_stall, on_retry_end=lambda _plan: self._end_retry("chunk"), server_timeout_s=self._read_timeout,
                classify=self.host.classify, refresh_token=self.host.refresh_token,
            )
        return self._content

    def _spawn_hook(self, directory: Path, pid: int) -> None:
        """Records the git group in the owner file of the directory it works in, for the read fetch that started it, else
        for the run that owns that repository."""
        reading = _READ_OWNERS.get()
        if reading is not None:
            # a read's fetch: the sweep must see its staging dir in use, here (it would remove a deleted connector's dir
            # under it, and the fetch would put the blobs back) and from another host sharing the volume (by its heartbeat)
            reading.files[layout.owner_file(directory)] = lifecycle.record_group(directory, pid, tick_s=WATCH_TICK_S)
            return
        for key, run in self._runs.items():
            if layout.repo_dir(self.cache_root, key) in directory.parents:
                run.on_spawn(directory, pid)

    async def _end_hook(self, directory: Path) -> None:
        """A fetch is about to remove ``directory``: whoever beats its owner file (a read's fetch or a sync run) stops first."""
        path = layout.owner_file(directory)
        for holder in (_READ_OWNERS.get(), *(run.owners for run in list(self._runs.values()))):
            if holder is not None and path in holder.files:
                await holder.release(path)

    # -- what the fetches teach the cost model ------------------------------------------------------------------------
    async def _ensure_learned(self) -> None:
        """Loads this account's saved rates and memory samples once per process (and again if the account changes)."""
        account = self._account_key()
        if self._learned_for == account:
            return
        kv = getattr(self.c, "config_service", None)
        if kv is None:
            self._learned_for = account
            return
        rates, rss = await learned.load(
            kv, str(self.c.data_entities_processor.org_id), account, self._rss_bootstrap, self.host.connector_type,
        )
        # What this process saw before the load was observed first-hand: it goes on top of the saved history.
        for kind, values in self.rates.to_dict().items():
            for value in values:
                rates.observe(kind, value)
        self.rates, self.rss = rates, rss
        self._learned_for = account  # only after the load: a load that was cancelled leaves the next sync to do it

    async def _load_stalled(self, key: RepoKey) -> None:
        """The repository's stalled-sync count as stored now: another worker's sync of it may have counted or ended it since
        this instance last did. Without a saved record (or a readable store) the count this instance kept stands."""
        kv = getattr(self.c, "config_service", None)
        if kv is None or self._learned_for is None:
            return
        n = await learned.stalled_syncs(
            kv, str(self.c.data_entities_processor.org_id), self._learned_for, self.host.connector_type,
            connector_id=str(self.c.connector_id), repo_id=key.repo_id,
        )
        if n:
            self._stalled_syncs[key] = n
        elif n == 0:
            self._stalled_syncs.pop(key, None)

    async def _lease(self, key: RepoKey) -> Lease | None:
        """The one gate in front of every way into git (listing, history, blob reads, content fetches, tree diffs): a lease on
        this repository's copy, or ``None`` (the REST path serves it). The lease marks the repository in use until the caller
        releases it, so another account's check that runs meanwhile finds it busy and neither drops nor settles with it;
        the caller holds it until the git operation, a queued read fetch included, has ended. The answer is asked of the
        disk every time, never remembered, so an instance of another account (a replaced one still finishing its sync) is
        turned away at once.
        - The account is unknown (the login did not resolve): the login is asked for again (at most every ``_LOGIN_RETRY_S``);
          while it stays unknown no git and one warning. The cache is kept.
        - Claim first, then ask: settled for this account means go.
        - Otherwise the claim is given back and ``check`` runs (it drops every copy nobody uses). A repository still in use is
          not used; otherwise it is claimed again and must still be this account's state, or another account has taken over
          in between and the REST path serves it.
        - The check cannot run (any exception): no git, one warning."""
        if not self._account_resolved():
            await self._retry_login()
        if not self._account_resolved():
            if not self._warned_unresolved:
                self._warned_unresolved = True
                logger.warning("github.git_sync.account_unresolved")
            return None
        self._warned_unresolved = False
        auth = await self._stamp_auth()
        if auth is None:
            return None  # what signs in is not known: the cache is neither judged nor used
        stamp = access_stamp(self._account_key(), auth)
        org, connector = str(self.c.data_entities_processor.org_id), str(self.c.connector_id)
        access = CacheAccess(self.cache_root, _HEARTBEATS)
        lease: Lease | None = None
        try:
            with contextlib.suppress(OSError):  # a directory nobody can write into cannot be claimed: the check handles it
                lease = access.claim(key)  # the claim is one step with the question: claim, then ask
            if lease is not None and access.owns(org, connector, stamp):  # one small file: read in place, on every blob read
                held, lease = lease, None
                return held
            if lease is not None:
                lease.release()
                lease = None
            result = await asyncio.to_thread(access.check, org, connector, stamp)
            if result.contended or layout.repo_dir(self.cache_root, key).name in result.busy:
                return None
            lease = access.claim(key)
            if access.current(org, connector, stamp):  # what is not this account's was just dropped, and the claim holds it off
                held, lease = lease, None
                return held
            return None
        except Exception as err:  # whatever stops the check, the cache is unknown: no git
            logger.warning("github.git_sync.access_check_failed error_class=%s", type(err).__name__)
            return None
        finally:
            if lease is not None:
                lease.release()

    async def _retry_login(self) -> None:
        """The ``/user`` call that failed at init is made again, at most every ``_LOGIN_RETRY_S`` (git is off only while the
        account stays unknown)."""
        resolve = getattr(self.c, "resolve_login", None)
        now = time.monotonic()
        if not callable(resolve) or now < self._login_retry_at:
            return
        self._login_retry_at = now + _LOGIN_RETRY_S
        with contextlib.suppress(Exception):
            await resolve()

    async def _drop_if_refused(self, key: RepoKey, failure: git_cli.GitFailure | None) -> None:
        """The host refused this account for this repository (403, 404, or a 401 that a renewal did not cure): its local copy goes,
        for a host that says so (``drops_cache_on_refusal``; GitHub keeps what it has). Nothing is removed from the graph here:
        only the API says a repository is gone."""
        if not self.host.drops_cache_on_refusal:
            return
        if failure is None or not (is_forbidden_or_missing(failure) or is_unauthorized(failure)):
            return
        logger.warning("github.git_sync.cache_dropped kind=%s detail=%s", failure.kind, failure.detail)
        await asyncio.to_thread(CacheAccess(self.cache_root, _HEARTBEATS).drop_repo, key)

    async def evict(self, repo_id: int | str) -> None:
        """A repository taken out of the connector: its local copy goes now, not when it ages out. One in use is left to the
        age sweep. Never raises: the repository is already gone from the graph."""
        try:
            await asyncio.to_thread(CacheAccess(self.cache_root, _HEARTBEATS).drop_repo, self.key_of(repo_id))
        except Exception as e:
            log_failure(logger, "github.git_sync.cache_evict_failed", e, level=logging.WARNING, include_error_text=False)

    async def _save_learned(self, key: RepoKey) -> None:
        """Saves the account's rates and ``key``'s stalled-sync count alone (the sync that just ran is the only one it knows)."""
        kv = getattr(self.c, "config_service", None)
        if kv is not None and self._learned_for is not None:
            await learned.save(
                kv, str(self.c.data_entities_processor.org_id), self._learned_for, self.rates, self.rss, self.host.connector_type,
                connector_id=str(self.c.connector_id), stalled={key.repo_id: self._stalled_syncs.get(key, 0)},
            )

    def _hold_listing(self, key: RepoKey, fetch: FetchObservation) -> None:
        """A listing's per-entry quantities are divided by the entries it really had, which are known only once it has been
        read: a finished listing is held until ``_settle_listing`` gives the count; a kill is observed at once."""
        if fetch.killed:
            self._observe(fetch)
        else:
            self._held_listing[key] = fetch

    def _settle_listing(self, key: RepoKey, entries: int) -> None:
        """Observes the held listing fetch of ``key`` with the entries it really had (0: not known, so no per-entry rate)."""
        fetch = self._held_listing.pop(key, None)
        if entries > 0 and self._size_kb.get(key):
            self.rates.observe("paths_per_kb", entries / self._size_kb[key])
        if fetch is not None:
            size = self._size_kb.get(key)
            if size and entries > 0 and fetch.bytes_received > 0:
                self.rates.observe("listing_bytes_per_kb", fetch.bytes_received / size)
            if size and fetch.first_progress_s is not None:
                typical = self.rates.estimate("connect_s", fetch.first_progress_s, PER_UNIT_QUANTILE)
                # a first byte within SLACK times the typical latency is latency, not the server enumerating the repository
                grown = fetch.first_progress_s - typical if fetch.first_progress_s >= SLACK * typical else 0.0
                self.rates.observe("first_byte_per_kb_s", max(0.0, grown) / size)
            self._observe(dataclasses.replace(fetch, units=max(0, entries)))

    def _observe(self, fetch: FetchObservation) -> None:
        if fetch.killed:
            # A kill is not a finished fetch: nothing eases back and nothing is learned into the history. If it was a slow link
            # (not a dead host) its rate lengthens the retry of this same fetch, and only that one: a retry that is killed too
            # gets nothing, so the lengthening cannot compound across attempts.
            sample = kill_sample_bps(fetch)
            if sample is not None and fetch.kind not in self._retry_bps:
                self._kill_bps[fetch.kind] = sample
            return
        self._kill_bps.pop(fetch.kind, None)
        self._retry_bps.pop(fetch.kind, None)  # a fetch finished: what it showed is in the history now
        observe_fetch(self.rates, fetch)
        self._relearn_after_success(fetch.kind)
        if fetch.kind == "listing" and fetch.units > 0 and fetch.bytes_received > 0:
            self.rates.observe("listing_bytes_per_unit", fetch.bytes_received / fetch.units)
        if fetch.kind == "chunk":
            self.rates.observe("chunk_s", fetch.elapsed_s)
            if fetch.objects and fetch.blob_bytes:
                self.rates.observe("blob_mean_bytes", fetch.blob_bytes / fetch.objects)
            if fetch.blob_p99_bytes:
                self.rates.observe("blob_p99_bytes", fetch.blob_p99_bytes)
            self.rss.observe(fetch.objects, fetch.largest, fetch.peak_anon_bytes)

    def _blob_p99(self) -> int:
        """What a blob of unknown size is priced at: the p99 of the sizes this account's fetches brought, the prior
        (1 MiB) until one has been seen. Sizes are otherwise known from the Trees API walk or a fetched chunk."""
        return max(1, int(self.rates.estimate("blob_p99_bytes", BOOTSTRAP_P99)))

    def _blob_mean(self) -> int:
        return max(1, int(self.rates.estimate("blob_mean_bytes", BOOTSTRAP_P99)))

    def _chunk_wants(self, key: RepoKey) -> int:
        """A chunk that had to be deferred is not planned again at the same size: each deferral halves the wants of
        the next sync's chunks (never below one), so a refusal that persists ends in chunks that are admitted."""
        return max(1, MAX_WANTS >> min(self._deferrals.get(key, 0), 20))

    def _read_timeout(self) -> float:
        """How long one read from ``content.git`` may take: the first byte, then the largest indexable blob at the low
        percentile of the whole-run rate this account has shown."""
        return first_byte_limit_s(self.rates, 0) + data_deadline_s(self.rates, CODE_FILE_MAX_SIZE_BYTES, "run_bps")

    def _units(self, key: RepoKey) -> int:
        """The size of a listing's work before it is fetched: the paths the last listing of this repository had; else, from the
        repository's own size (the API's, in KB) and the entries per KB this account's listed repositories had (their median);
        else the largest of the repositories this account has listed or the prior, whichever is more (a repository not listed
        before is not known to be small, so its first listing is not killed at a limit that only a small one fits)."""
        known = self._last_paths.get(key)
        if known:
            return known
        size = self._size_kb.get(key)
        if size and "paths_per_kb" in self.rates.to_dict():
            return max(1, int(size * self.rates.estimate("paths_per_kb", 0.0, 0.5)))
        return max(_TERMINAL_UNKNOWN_TOTAL, int(self.rates.estimate("paths_total", 0.0, 1.0)))

    def _listing_limits(self, key: RepoKey) -> Limits:
        units = self._units(key)
        # the median per entry: a one-entry listing is mostly fixed overhead and must not price a large one
        expected = units * self.rates.estimate("listing_bytes_per_unit", _PRIOR_LISTING_BYTES_PER_UNIT, 0.5)
        first_listing = key not in self._last_paths
        factor = self._stall_factor.get("listing", 1.0)
        cap: float | None = None
        if first_listing:
            # a repository never listed grows by its own kills, not by the factor every other repository's finished listing eases
            factor = max(factor, 2.0 ** min(self._dead.get(key, [0, 0])[1], 20))
            size = self._size_kb.get(key)
            if size:
                # The bound that governs its first-byte wait: the slowest honest first listing the priors measure for its size
                # (the listing's bytes, or the size times this account's median listing bytes per KB, over 1 MB/s, plus the
                # fixed work), never below the 25 s floor. The growth may reach it; it never goes above it.
                from_size = size * self.rates.estimate("listing_bytes_per_kb", _PRIOR_LISTING_BYTES_PER_KB, 0.5)
                worst = SLACK * (max(expected, from_size) / PRIOR_LOW_THROUGHPUT_BPS + PRIOR_FIRST_BYTE_S)
                cap = max(SLACK * PRIOR_FIRST_BYTE_S, worst)
        limits = fetch_limits(
            self.rates, units=units, expected_bytes=expected, key="listing_bps", factor=factor,
            kill_bps=self._retry_bps.get("listing"), size_kb=self._size_kb.get(key) if first_listing else None,
            first_listing=first_listing, first_byte_cap_s=cap,
        )
        if cap is not None:
            limits = limits._replace(first_byte_s=min(limits.first_byte_s, cap))
        return limits

    def _chunk_limits(self, plan: ChunkPlan) -> Limits:
        blob_bytes = chunk_expected_bytes(self.rates, plan.known, plan.unknown, BOOTSTRAP_P99)
        expected = blob_bytes * git_rates(self.rates).want_factor
        limits = fetch_limits(
            self.rates, units=len(plan.shas), expected_bytes=expected, key="run_bps", factor=self._stall_factor.get("chunk", 1.0),
            kill_bps=self._retry_bps.get("chunk"), kind="chunk",
        )
        # kills grow the first-byte wait, never past SLACK squared times what this chunk is priced at: a silent host costs a
        # bounded wait per kill (the listing's cap is the same pattern)
        cap = SLACK * SLACK * first_byte_limit_s(self.rates, len(plan.shas), kind="chunk")
        return limits._replace(first_byte_s=min(limits.first_byte_s, cap))

    def _learn_from_stall(self, kind: str) -> None:
        """A fetch of ``kind`` was killed for waiting too long for its first byte: the limit was too early for this host or
        this size, or the host is dead. The next limit of that kind doubles (a slow-but-alive host is not killed at the same
        point again). ``fetch_limits`` keeps the first-byte wait below the data deadline of the same fetch, which is derived
        from the bytes expected and the account's low-percentile rate: that, not a ratio, is the most a dead host can cost.
        A kill is not fed to the rates (only fetches that finished are evidence of how long a host takes), so one stalled chunk
        cannot stretch the listing's limit, and the other way."""
        self._stall_factor[kind] = min(2.0 * self._stall_factor.get(kind, 1.0), _MAX_STALL_FACTOR)
        # the rate this fetch showed when it was killed is held for its retry only (none when the kill had no sample)
        sample = self._kill_bps.pop(kind, None)
        if sample is None:
            self._retry_bps.pop(kind, None)
        else:
            self._retry_bps[kind] = sample

    def _relearn_after_success(self, kind: str) -> None:
        """A fetch of ``kind`` finished: its observed times are now in the rates, so the stall factor eases back."""
        if kind in self._stall_factor:
            self._stall_factor[kind] = max(1.0, self._stall_factor[kind] / 2.0)

    def _learn_listing_stall(self) -> None:
        self._learn_from_stall("listing")

    def _dead_on_first_listing(self, key: RepoKey, failure: git_cli.GitFailure) -> bool:
        """A first-byte kill of a repository never listed: its host (or the repository's route) is dead for us, and the REST path
        serves it. It is marked: the next 1, 3, 7, ... syncs go straight to REST (no listing fetch, no retry), then git is tried
        again, so a recovered host is found at exponentially growing spacing and a dead one costs one first-byte wait per try."""
        if failure.detail != "first_byte" or key in self._last_paths:
            return False
        kills = (self._dead.get(key) or [0, 0])[1] + 1
        # nothing is learned into the shared history from the kill: the repository's own mark grows its next wait (bounded)
        self._dead[key] = [2**kills - 1, kills]
        return True

    def _skipped_as_dead(self, key: RepoKey) -> bool:
        mark = self._dead.get(key)
        if mark is None or mark[0] <= 0:
            return False
        mark[0] -= 1
        return True

    def _end_retry(self, kind: str) -> None:
        """The retry of a killed fetch of ``kind`` has ended, finished or killed: the rate its kill showed prices nothing after."""
        self._retry_bps.pop(kind, None)
        self._kill_bps.pop(kind, None)

    def _learn_chunk_stall(self, plan: ChunkPlan) -> None:
        self._learn_from_stall("chunk")

    async def _refresh_own(self, key: RepoKey | None = None) -> None:
        """Measures (off the loop) this process's footprint in the cache and what the next listing refresh will need:
        its staging copy of the current listing version."""
        own = await self._footprint()
        need = Need()
        if key is not None:
            pointer = layout.listing_pointer(self.cache_root, key)
            with contextlib.suppress(OSError):
                version = layout.listing_version(self.cache_root, key, pointer.read_text("ascii").strip())
                if version.is_dir():
                    size, files = await asyncio.to_thread(_tree_stats, version)
                    need = Need(disk_bytes=size, inodes=files)
        self._own, self._need = own, need
        # the commit-date histories are the first to go when space runs short: listings and content need it more
        if key is not None and await self.history.yield_space(key, lambda: self._measure().disk_bytes):
            self._own = await asyncio.to_thread(_tree_stats, self.cache_root)

    async def _footprint(self) -> tuple[int, int]:
        own = await asyncio.to_thread(_tree_stats, self.cache_root)
        self._own_at = time.monotonic()
        return own

    def _measure(self, *, sample: bool = False) -> Budget:
        """The budget of the moment (no tree walk: the footprint is refreshed between chunks by ``_refresh_own``).
        Only ``sample=True`` (taken between chunks, right after a refresh) adds a measurement to the volume watch."""
        return measure_budget(
            self.cache_root, concurrent_fetches=1, ledger=self.ledger, cap_bytes=self.cap_bytes, used_bytes=self._own[0],
            own_inodes=self._own[1], need=self._need, watch=self.watch, sample=sample,
        )

    def _listing(self, repo: GhObject) -> ListingRepo:
        key = self.key_of(repo.id)
        size = getattr(repo, "size", None)
        if isinstance(size, (int, float)) and not isinstance(size, bool) and size > 0:
            self._size_kb[key] = float(size)
        runner = GitFetchRunner(
            self.git_bin, self._remote(repo).url, lambda: self._remote(repo).token, self.cache_root / ".git-home",
            on_spawn=self._spawn_hook, ca_file=self.ca_file,
            user=self.host.basic_user, classify=self.host.classify, refresh_token=self.host.refresh_token,
            # the listing fetch is held to the same measured disk budget and liveness rule as a content chunk
            fsize_bytes=lambda: self._measure().disk_bytes, limits=lambda: self._listing_limits(key), observer=lambda fetch: self._hold_listing(key, fetch),
        )
        return ListingRepo(self.cache_root, runner, git_bin=self.git_bin, home=self.cache_root / ".git-home", claim=lifecycle.claim, on_end=self._end_hook)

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
                await run.owners.beat()
                if reason is not None:
                    run.verdict = reason
                    run.kill_groups()
                    return
                await asyncio.sleep(WATCH_TICK_S)

        run.task = asyncio.ensure_future(watch())
        return run, watchdog

    def _finish(self, run: _Run) -> None:
        run.close()
        if self._runs.get(run.key) is run:  # a later run of the same repository keeps its own entry
            self._runs.pop(run.key)

    @staticmethod
    async def _gate(run: _Run, watchdog: lifecycle.Watchdog) -> None:
        reason = run.reason() or await watchdog.check() or run.reason()  # a stop raised during the status read counts
        if reason is not None:
            raise FetchStopped(reason)

    # -- housekeeping ---------------------------------------------------------------------------------------------------
    async def maybe_sweep(self) -> None:
        """The cache's own cleanup, not a side effect of a full sync: any sync entry (full or incremental) sweeps when the time
        since the last sweep is at least 100 times what that sweep took (a 1 % overhead bound, from the measured duration)."""
        if self._last_sweep is not None and time.monotonic() - self._last_sweep[0] < 100.0 * self._last_sweep[1]:
            return
        await self.sweep()

    async def sweep(self) -> None:
        """Remove what dead processes and gone connectors left behind, and the cache of a repository no longer synced (the age
        budget: four times the longest gap this account's repositories have shown between two syncs). Never fails a sync."""
        if not await self.enabled():
            return
        CacheAccess.start_run()
        started = time.monotonic()
        try:
            await self._sweep()
        finally:
            self._last_sweep = (time.monotonic(), max(time.monotonic() - started, 1e-3))

    async def _sweep(self) -> None:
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
            await Sweeper(
                self.cache_root, scratch=self.scratch, ledger=self.ledger, watcher=_HEARTBEATS,
                owed=getattr(self.c, "config_service", None),
                idle_repo_s=self._idle_repo_s(),
                own=(str(self.c.data_entities_processor.org_id), str(self.c.connector_id)),
                connector_type=self.host.connector_type,
            ).run_once(time.time(), live)
        except Exception as exc:
            logger.warning("github.git_mode.sweep_failed error_class=%s", type(exc).__name__)

    def _idle_repo_s(self) -> float | None:
        """The age after which a repository's cache is removed: SLACK squared times the longest gap between two syncs of one
        repository this account has shown (None until one repository has been synced twice: nothing is aged out on a guess)."""
        gaps = self.rates.to_dict().get("sync_gap_s")
        return SLACK * SLACK * max(gaps) if gaps else None

    def _note_sync(self, key: RepoKey) -> None:
        if key in self._retrying:
            # a retry within one sync: its milliseconds since the first attempt are no gap between syncs, and an idle age
            # learned from them would let the sweep remove the listing this retry has just published
            return
        now = time.time()
        before = self._synced_at.get(key)
        self._synced_at[key] = now
        if before is not None:
            self.rates.observe("sync_gap_s", now - before)

    async def close(self) -> None:
        """Closes the content readers; the connector's cleanup (also its deletion) sweeps the cache one last time first."""
        self._closed = True  # no read starts a fetch from here on
        reads = list(self._reading.values())
        for task in reads:
            task.cancel()
        await asyncio.gather(*reads, return_exceptions=True)  # their git groups are gone before the cache is swept
        await self.sweep()
        if self._content is not None:
            await self._content.close()

    # -- full sync ------------------------------------------------------------------------------------------------------
    async def _note_rename(self, repo: GhObject) -> GhObject | None:
        """The host redirected the repository's name. Drop the cached lookup and read the repository again: if GitHub
        names it differently that is the new name, remembered for every later fetch of the repository (``_remote``), and
        the repository as it is now is returned. ``None``: not a rename (git does not say where a refused redirect
        pointed, and a host's redirect is never followed)."""
        runtime = self.c.runtime
        current = self._names.get(repo.id, repo.full_name)
        fresh: GhObject | None = None
        with contextlib.suppress(Exception):
            await runtime.forget_repo_lookup(repo.id)
            res = await runtime.get_repo_by_id(repo.id)
            fresh = getattr(res, "data", None) if getattr(res, "success", False) else None
        new_name = getattr(fresh, "full_name", None)
        if not new_name or new_name == current:
            return None  # git does not say where a refused redirect pointed: only GitHub's own answer names a rename
        self._names[repo.id] = new_name  # every fetch of this repository now goes to the new name (``_remote``)
        return fresh if fresh is not None else repo

    async def _with_retries(self, run: Callable[[GhObject], Awaitable[Any]], repo: GhObject) -> Any:  # noqa: ANN401
        """Runs one attempt and applies the two retries a listing fetch is owed, each at most once whatever the order they
        come in: a fetch killed for time is run again with the limits the kill taught, and one the host redirected
        is run again under the name GitHub now gives the repository. Anything else ends it."""
        key = self.key_of(repo.id)  # the id, not the name: a renamed repository is the same one
        stalls = renames = 0
        try:
            while True:
                try:
                    outcome = await run(repo)
                finally:
                    self._retrying.add(key)  # any further attempt is a retry of this sync
                    if stalls:
                        self._end_retry("listing")  # this was the stall retry: however it ended (even cancelled), its kill rate is spent
                if isinstance(outcome, _Stalled) and stalls < 1:
                    stalls += 1
                    continue
                if isinstance(outcome, _Redirected) and renames < 1:
                    renames += 1
                    fresh = await self._note_rename(repo)
                    if fresh is None:
                        return None
                    repo = fresh
                    continue
                return None if isinstance(outcome, (_Redirected, _Stalled)) else outcome
        finally:
            self._retrying.discard(key)

    async def full_sync(self, repo: GhObject, head_sha: str) -> bool | None:
        """True / False: git mode ran to its end (False: the checkpoint must not advance). None: use the REST path.
        A redirect of the repository's name is retried once under the name GitHub now gives it."""
        done = await self._with_retries(lambda current: self._full_sync_once(current, head_sha), repo)
        if done is False:
            # Some stored records of this repository may be neither written nor noted kept: the unlink after a full sync
            # must not take their links.
            self._note_gap()
        return done  # type: ignore[return-value]

    def _note_gap(self) -> None:
        note = getattr(self.c.data_entities_processor, "note_full_sync_gap", None)
        if callable(note):
            note(self.c.connector_id)

    def _note_kept(self, index: RepoIndex, *, kept_only: bool) -> None:
        """Coverage of a platform full sync: the stored records this sync does not write (unchanged, deferred, oversize,
        or kept because a prune was refused) are noted kept, one call per page of the index, so the unlink after the sync
        leaves their links alone. A record written as well is noted twice, which does no harm."""
        processor = self.c.data_entities_processor
        for ids in index.stored_record_ids(kept_only=kept_only):
            # Read through the repository, whose access is written every sync: a file has no grant of its own.
            processor.note_kept_records(self.c.connector_id, ids, access_read=True)

    async def _full_sync_once(self, repo: GhObject, head_sha: str) -> bool | None | object:
        if not await self.enabled():
            return None
        key = self.key_of(repo.id)
        if self._skipped_as_dead(key):
            return None  # its git host was dead on the first listing: the REST path, git again on the exponential spacing
        self._note_sync(key)
        await self._ensure_learned()
        await self._load_stalled(key)
        lease = await self._lease(key)
        if lease is None:
            return None
        try:
            run, watchdog = self._start(key)
        except BaseException:
            lease.release()
            raise
        refused: git_cli.GitFailure | None = None
        try:
            return await self._full_sync(repo, head_sha, key, run, watchdog)
        except FetchStopped as stopped:
            logger.info("github.git_sync.stopped reason=%s", stopped.reason.value)
            return False
        except ListingError as err:
            refused = err.failure
            logger.warning("github.git_sync.listing_failed kind=%s", err.failure.kind)
            if err.failure.kind == "stalled":
                self._learn_listing_stall()
                if self._dead_on_first_listing(key, err.failure):
                    logger.warning("github.git_sync.dead_host first listing; REST for the next %d syncs", self._dead[key][0])
                    return None  # no same-sync retry: the REST path serves this sync
                return _Stalled()
            if err.failure.kind == "redirect":
                return _Redirected()
            return False if err.failure.kind == "stopped" else None
        except Exception as exc:  # fail closed: whatever git mode could not do, the per-file path still can
            logger.warning("github.git_sync.failed error_class=%s", type(exc).__name__, exc_info=True)
            return None
        finally:
            self._finish(run)
            lease.release()  # before the drop: a repository in use is not dropped
            await self._save_learned(key)
            await self._drop_if_refused(key, refused)

    async def _full_sync(
        self, repo: GhObject, head_sha: str, key: RepoKey, run: _Run, watchdog: lifecycle.Watchdog
    ) -> bool:
        r = self.r
        listing_repo = self._listing(repo)
        started = time.monotonic()
        await self._refresh_own(key)
        if self._measure(sample=True).disk_bytes <= 0:
            raise ListingError(git_cli.GitFailure("disk", "budget"))  # nothing to fetch into: the API path lists
        listing = await listing_repo.refresh(key, head_sha, stop=run)
        await self.sweep()
        index = RepoIndex(self.scratch / f"index.{uuid.uuid4().hex}.sqlite")
        try:
            counts = ListingCounts()
            folders: set[str] = set()
            code_on, tests_on = r._code_files_indexing_enabled(), r._test_files_indexing_enabled()

            # The same guard the REST walk applies before a prune (an Include entry that selects nothing, filters that leave no file).
            tally = FilterTally(r._policy)

            def keep_path(raw: bytes) -> bool:
                # The policy sees the path as git has it (decoded bytes), not the stored, percent-encoded form.
                path = raw.decode("utf-8", "surrogateescape")
                if tally.active:
                    tally.add((path,))
                return r._keeps_file(path)

            # ls-tree, its parsing and the index writes run in a worker thread (``stream_listing``): the loop keeps running.
            batches = stream_listing(listing_repo, listing, index, keep_path, counts)
            async with contextlib.aclosing(batches):
                async for batch in batches:
                    await self._gate(run, watchdog)
                    kept = [(p, s) for p, s in batch if r._keeps_folder(p)]
                    folders.update(p for p, _ in kept)
                    if not await self._persist_folders(repo, kept, code_on=code_on):
                        return False
            self.rates.observe("listing_s", time.monotonic() - started)
            # Judged on the stored nested rules; learned after the listing, by blob sha (a changed file is read again).
            await r._learn_nested(repo, head_sha, counts.nested_gitattributes)
            stored_folders = await self._page_stored(repo, index)
            index.mark_complete()
            self._last_paths[key] = counts.kept + counts.folders
            self._dead.pop(key, None)
            self._read_backoff.pop(key, None)  # the host served a whole listing: reads try git again
            self.rates.observe("paths_total", counts.kept + counts.folders)
            self._settle_listing(key, counts.kept + counts.folders)
            self._top_folders[key] = sum(1 for path in folders if "/" not in path)
            logger.debug(
                "github.git_sync.listed folders=%d kept=%d excluded=%d gitlinks=%d",
                counts.folders, counts.kept, counts.excluded, counts.gitlinks,
            )

            why = tally.refusal(repo.full_name, head_sha)
            if why is not None:
                self._note_kept(index, kept_only=False)
                await r._refuse(repo, head_sha, why)
                return False  # nothing is written for files nor pruned, and the checkpoint stays
            self._note_kept(index, kept_only=True)  # every stored record the listing still has is covered, whatever happens next
            for ids in index.unchanged_record_ids():  # most of them are not written, and the page would say they were not found
                self.c.progress.note_unchanged(ids)
            await self._evict_terminal(key, index)
            classified_at = time.monotonic()
            ok = await self._classify_and_persist(repo, head_sha, key, index, run, watchdog, code_on=code_on, tests_on=tests_on)
            if not ok:
                return False
            if counts.kept:
                self.rates.observe("full_per_path_s", (time.monotonic() - classified_at) / counts.kept)
            await self._gate(run, watchdog)
            proved_empty = counts.kept == 0 and await asyncio.to_thread(listing_repo.head_is_empty, listing.version_dir, head_sha)
            return await self._prune(
                repo, index, counts.kept, folders, stored_folders, gate=lambda: self._gate(run, watchdog), proved_empty=proved_empty,
                also_listed=counts.excluded + counts.gitlinks + counts.folders,
            )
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
                    row = StoredRow.from_record(rec, path.encode("utf-8"), org_id=org, external_id=blob_external_id(repo.id, path))
                    if getattr(rec, "size_in_bytes", None) is None:
                        # An unchanged file is not saved, so one stored without its size would never get it. With no stored sha to
                        # match it is saved once more; ``revision`` still matches, so it is not indexed again.
                        row = dataclasses.replace(row, sha=None)
                    rows.append(row)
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

    async def _evict_settled_packs(self, repo: GhObject, key: RepoKey) -> None:
        """An incremental run adds one pack to ``content.git`` per changed set; without this only a full sync removed any, so the
        directory grew by a pack per run. A pack goes once every record it served is past indexing (or gone): the stored
        statuses are read in pages of ``_STATUS_PAGE`` (one read each, not one per member) and the check stops at the first
        page that holds a pending one."""
        cache = self.content
        processor = self.c.data_entities_processor
        for pack in cache.pack_members(key):
            settled = True
            for start in range(0, len(pack.record_ids), _STATUS_PAGE):
                ids = [blob_external_id(repo.id, path) for path in pack.record_ids[start : start + _STATUS_PAGE]]
                found = await processor.get_records_by_external_ids(self.c.connector_id, ids)
                if any(_status_of(rec) in PENDING for rec in found.values()):
                    settled = False
                    break
            if settled:
                await cache.evict_packs(key, [pack.pack])

    def _incoming(self, repo: GhObject, head_sha: str, *, code_on: bool, tests_on: bool) -> Callable[[KeptEntry], Record]:
        r = self.r

        def build(kept: KeptEntry, size: int | None = None) -> Record:
            return r._build_code_file_record(
                repo, kept.path.decode("utf-8"), kept.sha, code_on, tests_on, commit_sha=head_sha, size=size
            )

        return build

    async def _classify_and_persist(
        self, repo: GhObject, head_sha: str, key: RepoKey, index: RepoIndex, run: _Run, watchdog: lifecycle.Watchdog,
        *, code_on: bool, tests_on: bool,
    ) -> bool:
        r = self.r
        build = self._incoming(repo, head_sha, code_on=code_on, tests_on=tests_on)
        now: list[KeptEntry] = []
        ok = True
        walked = False

        async def measure() -> None:
            """The sizes from the Trees API, asked for at most once. A git fetch measures what it brings; a file that no fetch
            brings would be stored without a size."""
            nonlocal walked
            if not walked:
                walked = True
                await self._size_walk(repo, head_sha, index, run, watchdog)

        async def save_now() -> bool:
            await measure()
            await self._gate(run, watchdog)
            sizes = index.sizes([k.sha for k in now])
            return await r._process_records([build(k, sizes.get(k.sha)) for k in now])

        for decision, item in index.classify(would_publish_for(build)):
            if decision is Decision.PERSIST_NOW:
                assert isinstance(item, KeptEntry)
                now.append(item)
                if len(now) >= self.c.batch_size * 4:
                    ok = await save_now() and ok
                    now = []
        if now:
            ok = await save_now() and ok
        n_need, n_known, known_bytes = index.held_stats()
        if n_need == 0:
            self._stalled_syncs.pop(key, None)  # a sync with no stall ends the run, as in _git_content
            return ok
        if n_need > n_known and not walked and await self._size_walk_pays(n_need - n_known, self._top_folders.get(key, 1)):
            await measure()
            n_need, n_known, known_bytes = index.held_stats()
        source = await self._choose(repo, key, index, n_need, n_known, known_bytes)
        self.stats.source = source
        logger.debug("github.git_sync.content_source source=%s held=%d", source, n_need)
        if source == "api":
            if n_need > n_known:
                await measure()
            for batch in index.iter_held_paths():
                await self._gate(run, watchdog)
                ok = await r._process_records(self._held_records(build, batch)) and ok
            await self._owed(repo, key, n_need, persisted=True)
            if ok:
                self._stalled_syncs.pop(key, None)
            return ok
        return await self._git_content(repo, head_sha, key, index, run, watchdog, code_on=code_on, tests_on=tests_on) and ok

    @staticmethod
    def _held_records(build: Callable[..., Record], batch: Iterable[HeldBlob]) -> list[Record]:
        """The records of held blobs the per-file path will read, each with the size the walk measured (None: not measured), so
        a file over the limit is stored AUTO_INDEX_OFF with its reason on this path as on the REST full sync."""
        return [build(KeptEntry(h.path, h.sha, 0o100644), h.size_est) for h in batch]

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

        started = time.monotonic()
        oversize_bytes = 0
        call_blobs: set[str] = set()
        deferred_any = stalled_any = False
        deferred: Counter[str] = Counter()
        steps = content_steps(
            self.content, key, index.held(), measure=lambda: self._measure(sample=True),
            blob_cap=chunk_floor(None, all_measured=False), oversize_above=CODE_FILE_MAX_SIZE_BYTES, stop=run,
            members_for=members_for, p99=self._blob_p99(), refresh=lambda: self._refresh_own(key),
            admission_wait=self._admission_wait, model=self.rss, max_wants=self._chunk_wants(key),
        )
        async with contextlib.aclosing(steps):
            async for step in steps:
                await self._gate(run, watchdog)
                self.stats.chunks += 1
                logger.debug("github.git_sync.chunk kind=%s reason=%s failure=%s blobs=%d", step.kind.value, step.reason, step.failure, len(step.shas))
                if step.kind is StepKind.DEFERRED:
                    self.stats.deferred += len(step.shas)
                    deferred[f"{step.reason}/{step.failure}" if step.failure else step.reason] += len(step.shas)
                    complete = False
                    deferred_any = True
                    if step.failure.startswith("stalled:"):
                        stalled_any = True
                        self._stall_factor.pop("chunk", None)  # the plan gave up on the host: the next one starts at its own price
                    continue
                if step.kind is StepKind.REST:
                    self.stats.rest += len(step.shas)
                if step.sizes:
                    index.set_sizes(step.sizes.items())
                if step.kind is StepKind.OVERSIZE:
                    oversize_bytes += sum(step.sizes.values())
                call_blobs.update(step.shas)
                # A step can hold the whole repository: build and save its records a slice at a time, each behind the gate,
                # so the heap holds one slice of Records, not one per file of the step.
                for part in itertools.batched(index.held_paths(list(step.shas)), self.c.batch_size * 4):
                    await self._gate(run, watchdog)
                    records = [
                        r._build_code_file_record(
                            repo, held.path.decode("utf-8"), held.sha, code_on, tests_on,
                            size=step.sizes.get(held.sha, held.size_est),  # a REST fallback keeps the size the walk measured
                            commit_sha=head_sha,
                        )
                        for held in part
                    ]
                    if not await r._process_records(records):
                        complete = False
                    self.stats.persisted += len(part)
        if deferred:
            logger.info(
                "github.git_sync.deferred blobs=%d reasons=%s", sum(deferred.values()),
                ",".join(f"{reason}:{n}" for reason, n in sorted(deferred.items())),
            )
        elapsed = max(time.monotonic() - started, 1e-3)
        self.rates.observe("sync_s", elapsed)
        if call_blobs:  # the distinct blobs of this call, not the records persisted over every call so far
            self.rates.observe("oversize_per_blob_bytes", oversize_bytes / len(call_blobs))
        if stalled_any:
            self._stalled_syncs[key] = self._stalled_syncs.get(key, 0) + 1
        else:
            self._stalled_syncs.pop(key, None)  # a sync with no stall ends the run
        if complete:
            self._deferrals.pop(key, None)
        elif deferred_any:
            # One count per sync that had to defer (not per deferred chunk: a busy sync defers hundreds): the next sync
            # plans chunks half the size, a sync that completes restores them.
            self._deferrals[key] = self._deferrals.get(key, 0) + 1
        return complete

    async def _price(self, n_need: int, n_known: int, known_bytes: int) -> SourceDecision:
        """The cost rule for ``n_need`` held blobs: git when sooner and cheaper than one REST call per blob, the account's owed
        calls counted, priced with this account's observed rates and the fitted memory model."""
        await self._ensure_learned()
        window = self._account_window()
        outstanding = await self._outstanding(window)
        inputs = SourceInputs(
            n_need=n_need, n_known=n_known, known_bytes=known_bytes, unknown_blob_bytes=self._blob_mean(),
            outstanding=outstanding, account=window, git=git_rates(self.rates), budget=self._measure(),
            # memory must admit at least the smallest chunk: one member of unknown size at the floor
            fetch_anon_bytes=self.rss.expected(1, chunk_floor(None, all_measured=False)),
        )
        return choose_source(inputs, self._mode())

    async def _choose(self, repo: GhObject, key: RepoKey, index: RepoIndex, n_need: int, n_known: int, known: int) -> str:
        if self._stalled_syncs.get(key, 0) >= STALLED_SYNCS_TO_REST:
            # the host stalled every chunk of this repository so many syncs running: its files are read per file this once
            # (persisted, they leave the held set; a file that changes later tries git again)
            # the streak stays until those reads are saved: a sync that cannot save them all reads per file again
            logger.warning("github.git_sync.decision source=api reason=stalled_syncs syncs=%d", self._stalled_syncs[key])
            # index-time reads of these files go to REST too, not to the silent host first (the listing cleared the back-off)
            self._back_off(key)
            await self._owed(repo, key, n_need, persisted=False)
            return "api"
        decision = await self._price(n_need, n_known, known)
        logger.debug(
            "github.git_sync.decision source=%s reason=%s t_git_s=%.1f t_api_s=%.1f chunks=%d",
            decision.source.value, decision.reason.value, decision.t_git_s, decision.t_api_s, decision.chunks,
        )
        if decision.source.value == "api":
            await self._owed(repo, key, n_need, persisted=False)
        return decision.source.value

    async def _size_walk_pays(self, n_unknown: int, top_folders: int) -> bool:
        """The cost rule prices the Trees API size walk (``use_size_walk``): its calls against the chunks that blob sizes save (a
        chunk of unmeasured blobs is planned at the p99 size, one of measured blobs at what they weigh) and the bytes
        of blobs too large to index that would be downloaded to find that out. Both come from what this account's
        fetches have shown; until something was observed nothing is saved and the walk is not run."""
        if n_unknown <= 0 or self._mode() == "api":
            return False
        rates = git_rates(self.rates)
        cap = chunk_capacity(self._measure(), rates.want_factor)
        mean = self._blob_mean()
        saved = max(0, math.ceil(n_unknown * self._blob_p99() / cap) - math.ceil(n_unknown * mean / cap)) if cap > 0 else 0
        oversize = int(self.rates.estimate("oversize_per_blob_bytes", 0.0) * n_unknown)
        walk = use_size_walk(max(1, top_folders), self._account_window().price, oversize, rates, saved)
        logger.debug("github.git_sync.size_walk walk=%s unknown=%d chunks_saved=%d calls=%d", walk, n_unknown, saved, max(1, top_folders))
        return walk

    async def _size_walk(self, repo: GhObject, head_sha: str, index: RepoIndex, run: _Run, watchdog: lifecycle.Watchdog) -> None:
        """Sizes of every blob by the Trees API (one recursive call, split into subtrees where GitHub truncates). A
        failed or partial walk only leaves some sizes unknown: the chunks are then planned as before."""
        c = self.c
        owner, name = repo.owner.login, repo.name
        queue: deque[tuple[str, bool]] = deque([(head_sha, True)])
        while queue:
            sha, recursive = queue.popleft()
            await self._gate(run, watchdog)
            res = await c.runtime.ds_call(c.data_source.get_git_tree, owner, name, sha, recursive)
            if not res.success or res.data is None:
                continue
            entries = list(res.data.tree or [])
            if getattr(res.data, "truncated", False) and recursive:
                queue.append((sha, False))  # too large for one call: this level, then each subtree on its own
                continue
            index.set_sizes(
                (el.sha, int(el.size)) for el in entries if el.type == "blob" and getattr(el, "size", None) is not None
            )
            if not recursive:
                queue.extend((el.sha, True) for el in entries if el.type == "tree")

    def _admission_wait(self, waited_s: float) -> float | None:
        """A chunk the memory ledger would not admit: wait for the holders of the memory (about one observed chunk's
        time) while the total wait stays within what a deferral costs (the next sync repeats the listing and the sync),
        else defer. Never REST: a memory squeeze is no reason to spend one API call per blob."""
        wait = self.rates.estimate("chunk_s", BOOTSTRAP_GIT.connect_s + BOOTSTRAP_GIT.build_s)
        defer = self.rates.estimate("sync_s", 0.0) + self.rates.estimate("listing_s", DELTA_BOOTSTRAP.full_listing_s)
        return wait if wait_or_defer(waited_s + wait, defer) == "wait" else None

    def _account_window(self) -> AccountWindow:
        ds = self.c.data_source
        seen = getattr(ds, "_budgets", {}).get("core") if ds is not None else None
        reserve = int(getattr(ds, "_reserve_percent", 0) or 0)
        if not seen:
            return AccountWindow(limit=5000, remaining=5000, reset_in_s=3600.0, window_s=3600.0, reserve_percent=reserve)
        limit, remaining, reset = seen
        return AccountWindow(limit, remaining, max(0.0, reset - time.time()), 3600.0, reserve)

    def _account_resolved(self) -> bool:
        login = getattr(self.c, "_github_login", None)
        return isinstance(login, str) and bool(login)

    async def _stamp_auth(self) -> str | None:
        """The auth part of the cache's access stamp; ``None``: it cannot be read now (no git)."""
        return str(getattr(self.c, "auth_type", "") or "")

    def _account_key(self) -> str:
        """The account the REST pool and the owed calls belong to: the GitHub login the connector resolved at init
        (with the host it is on). It does not change when the access token is refreshed, which a token hash did; a
        connector that has not resolved one is its own account (it then shares its pool with nobody)."""
        login = getattr(self.c, "_github_login", None)
        if isinstance(login, str) and login:
            return hashlib.sha256(f"{self._web_base()}|{login.lower()}".encode()).hexdigest()[:16]
        return f"connector-{self.c.connector_id}"

    def _owed_ledger(self) -> OwedLedger:
        return OwedLedger(
            self.c.config_service, org_id=str(self.c.data_entities_processor.org_id), connector_id=str(self.c.connector_id),
            connector_type=self.host.connector_type,
        )

    async def _outstanding(self, window: AccountWindow) -> int:
        """Calls already owed on this account by every connector. An unreadable ledger is a full window, never 0.
        The sum is read at most as often as the read pays for itself (``AmortisedOutstanding``)."""
        self._full_window = window.usable_per_window
        try:
            return await self._outstanding_cache.get()
        except LedgerUnavailable:
            return window.usable_per_window

    async def _read_outstanding(self) -> int:
        ledger = self._owed_ledger()
        account = self._account_key()
        if not self._owed_migrated:
            self._owed_migrated = True
            with contextlib.suppress(LedgerUnavailable):
                await ledger.forget_other_accounts(account)
        return await ledger.sum_for_account(
            account, str(self.c.data_entities_processor.org_id), self._count_pending, full_window=self._full_window
        )

    async def _count_pending(self, key: RepoKey) -> int:
        graph = getattr(self.c.data_entities_processor.data_store_provider, "graph_provider", None)
        if graph is None:
            raise LedgerUnavailable("no graph to count pending records in")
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
            self._outstanding_cache.adjust(n - self._owed_mine.get(key, 0))
            self._owed_mine[key] = n

    # -- prune ----------------------------------------------------------------------------------------------------------
    async def _prune(
        self, repo: GhObject, index: RepoIndex, kept: int, folders: set[str], stored_folders: dict[str, str],
        gate: Callable[[], Awaitable[None]] | None = None, *, proved_empty: bool = False, also_listed: int = 0,
    ) -> bool:
        """Prunes what the listing no longer has, in batches; ``gate`` (the stop check) runs before each batch, so a stop that
        arrives between two batches submits no further delete. A listing with nothing in it at all (no kept file, and no excluded
        entry, gitlink or folder: ``also_listed``) prunes only when git proved the branch empty (``proved_empty``: the head's tree
        is the empty tree); any other empty answer keeps everything and withholds the checkpoint (False), so the next sync lists
        again. A listing that has entries but keeps none (everything excluded) is complete: ``FilterTally.refusal`` has already
        judged it, and the prune runs."""
        r = self.r
        rows = list(index.prune_set())
        blob_ids = [row.record_id for row in rows]
        already_trashed = {row.record_id for row in rows if row.trashed}  # a trashed record the cascade cannot find is not a failure
        stale_folders = [(p, i) for p, i in stored_folders.items() if p not in folders]
        if kept == 0 and also_listed == 0 and (blob_ids or stale_folders) and not proved_empty:
            logger.error("github.git_sync.prune_refused reason=empty_listing records=%d", len(blob_ids) + len(stale_folders))
            self._note_kept(index, kept_only=False)
            return False
        deepest_first = [i for _, i in sorted(stale_folders, key=lambda x: x[0].count("/"), reverse=True)]
        ordered = [*blob_ids, *deepest_first]
        if not ordered:
            return True
        logger.debug("github.git_sync.pruning records=%d", len(ordered))
        for start in range(0, len(ordered), PRUNE_BATCH):
            if gate is not None:
                await gate()
            if not await r._cascade_delete(repo, ordered[start : start + PRUNE_BATCH], already_trashed):
                return False
        return True

    # -- incremental ----------------------------------------------------------------------------------------------------
    def _delta_rates(self) -> DeltaRates:
        """The delta-versus-full-sync prices from this account's observations (the bootstrap for what is unseen)."""
        return DeltaRates(
            delta_per_path_s=self.rates.estimate("delta_per_path_s", DELTA_BOOTSTRAP.delta_per_path_s),
            full_listing_s=self.rates.estimate("listing_s", DELTA_BOOTSTRAP.full_listing_s),
            full_per_path_s=self.rates.estimate("full_per_path_s", DELTA_BOOTSTRAP.full_per_path_s),
        )

    async def delta(
        self, repo: GhObject, from_sha: str, to_sha: str
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str]] | _GitStopped | None:
        """``(deletes, adds, modifies)`` from a shallow tree-only fetch of ``to_sha`` and ``git diff-tree`` against the
        previously synced commit. ``None``: git cannot give it (or a full sync is cheaper); the Compare path runs.
        A redirect of the repository's name is retried once under the name GitHub now gives it."""
        return await self._with_retries(lambda current: self._delta_once(current, from_sha, to_sha), repo)  # type: ignore[return-value]

    async def _delta_once(
        self, repo: GhObject, from_sha: str, to_sha: str
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str]] | None | object:
        if not await self.enabled():
            return None
        key = self.key_of(repo.id)
        if self._skipped_as_dead(key):
            return None
        self._note_sync(key)
        await self.maybe_sweep()  # the cache cleans itself on incremental syncs too, not only when a full one happens
        run, _watchdog = self._start(key)
        refused: git_cli.GitFailure | None = None
        lease: Lease | None = None
        try:
            listing_repo = self._listing(repo)
            await self._ensure_learned()
            lease = await self._lease(key)
            if lease is None:
                return None
            await self._refresh_own(key)
            if self._measure(sample=True).disk_bytes <= 0:
                return None
            listing = await listing_repo.refresh(key, to_sha, stop=run)
            self._settle_listing(key, 0)  # a delta brings the changed trees only: no per-entry rate comes from it
            if not await asyncio.to_thread(listing_repo.has_commit_tree, listing.version_dir, from_sha):
                return None  # the checkpoint's commit is not in this listing: Compare / tree diff decide
            mapped_at = time.monotonic()
            diff = off_loop(listing_repo.diff_tree(listing, from_sha), kill=listing_repo.kill_streams)
            total = self._last_paths.get(key) or int(self.rates.estimate("paths_total", _TERMINAL_UNKNOWN_TOTAL))
            async with contextlib.aclosing(diff):
                mapped = await self._stream_delta(diff, total)
            if mapped is None:
                return None
            deletes, adds, modifies = mapped
            changed = len(deletes) + len(adds) + len(modifies)
            if changed:
                self.rates.observe("delta_per_path_s", (time.monotonic() - mapped_at) / changed)
            return deletes, adds, modifies
        except FetchStopped:
            return STOPPED  # not None: None is the license to use Compare
        except ListingError as err:
            refused = err.failure
            logger.warning("github.git_sync.delta_failed kind=%s", err.failure.kind)
            if err.failure.kind == "stalled":
                self._learn_listing_stall()
                if self._dead_on_first_listing(key, err.failure):
                    return None
                return _Stalled()
            return _Redirected() if err.failure.kind == "redirect" else None
        except Exception as exc:  # fail closed: whatever git mode could not do (a full disk), Compare and the full sync still can
            logger.warning("github.git_sync.delta_failed error_class=%s", type(exc).__name__, exc_info=True)
            return None
        finally:
            self._finish(run)
            if lease is not None:
                lease.release()  # before the drop: a repository in use is not dropped
            await self._drop_if_refused(key, refused)

    async def _stream_delta(
        self, diff: AsyncIterator[DiffEntry], total: int
    ) -> tuple[dict[str, str], dict[str, str], dict[str, str]] | None:
        """Maps the diff as it streams, in batches, and stops reading the moment the changes already seen make a full walk the
        cheaper source (``choose_delta``): a branch replacement is neither held in memory nor mapped on the loop in one piece."""
        deletes: dict[str, str] = {}
        adds: dict[str, str] = {}
        modifies: dict[str, str] = {}
        batch: list[DiffEntry] = []

        def fold() -> bool:
            d, a, m = map_diff(batch)
            deletes.update(d)
            adds.update(a)
            modifies.update(m)
            batch.clear()
            changed = len(deletes) + len(adds) + len(modifies)
            if choose_delta(changed, total, self._delta_rates()) == "full_sync":
                logger.info("github.git_sync.delta_too_large changed>=%d total=%d", changed, total)
                return True
            return False

        async for entry in diff:
            batch.append(entry)
            if len(batch) >= DELTA_BATCH and fold():
                return None
        if batch and fold():
            return None
        return deletes, adds, modifies

    async def delta_content(
        self, repo: GhObject, path_to_sha: dict[str, str], head_sha: str
    ) -> dict[str, int] | _GitStopped | None:
        """Fetches the changed blobs as blob wants (when the cost rule says git is cheaper) and returns ``{path: size}`` of those now
        in ``content.git``. ``None``: REST reads them at index time."""
        if not path_to_sha or not await self.enabled():
            return None
        key = self.key_of(repo.id)
        lease = await self._lease(key)
        if lease is None:
            return None
        try:
            decision = await self._price(len(set(path_to_sha.values())), 0, 0)  # the same cost rule, from the same observations
            if decision.source.value == "api":
                lease.release()
                return None
            run, watchdog = self._start(key)
        except Exception as exc:  # fail closed: REST reads the changed files at index time
            lease.release()
            logger.warning("github.git_sync.delta_price_failed error_class=%s", type(exc).__name__)
            return None
        except BaseException:
            lease.release()
            raise
        sizes: dict[str, int] = {}
        try:
            self._repos[key] = repo
            await self._evict_settled_packs(repo, key)
            by_sha: dict[str, list[str]] = {}
            for path, sha in path_to_sha.items():
                by_sha.setdefault(sha, []).append(path)
            held = [HeldBlob(paths[0].encode("utf-8"), sha, None, None) for sha, paths in sorted(by_sha.items())]
            steps = content_steps(
                self.content, key, held, measure=lambda: self._measure(sample=True),
                blob_cap=chunk_floor(None, all_measured=False), oversize_above=CODE_FILE_MAX_SIZE_BYTES, stop=run,
                members_for=lambda shas: {s: by_sha[s] for s in shas}, refresh=lambda: self._refresh_own(key),
                admission_wait=self._admission_wait, model=self.rss,
            )
            async with contextlib.aclosing(steps):
                async for step in steps:
                    await self._gate(run, watchdog)
                    if step.kind is StepKind.DEFERRED and step.failure.startswith("stalled:"):
                        self._stall_factor.pop("chunk", None)  # as in a full sync: the next plan starts at its own price
                    for sha, size in step.sizes.items():
                        for path in by_sha[sha]:
                            sizes[path] = size
            return sizes
        except FetchStopped:
            return STOPPED
        except Exception as exc:  # fail closed: REST reads the changed files at index time
            logger.warning("github.git_sync.delta_content_failed error_class=%s", type(exc).__name__, exc_info=True)
            return None
        finally:
            self._finish(run)
            lease.release()

    # -- serving --------------------------------------------------------------------------------------------------------
    async def read_blob(self, repo_id: int, sha: str, *, max_bytes: int | None = None) -> bytes | None:
        """The blob from ``content.git`` (hashed against its sha), or ``None``: per-file REST serves it. Over
        ``max_bytes`` it raises ``BlobTooLarge`` without reading the blob into memory."""
        if self._enabled is not True and not await self.enabled():
            return None
        key = self.key_of(repo_id)
        if not (layout.content_dir(self.cache_root, key) / "HEAD").exists():
            return None
        lease = await self._lease(key)
        if lease is None:
            return None
        try:
            return await self.content.read_blob(key, sha, max_bytes=max_bytes)
        finally:
            lease.release()

    async def fetch_blobs(self, repo: GhObject, members: Mapping[str, Sequence[str]]) -> bool:
        """Fetches blobs a read missed (``members``: sha -> paths) into ``content.git`` by sha, for the read to try again.
        False when git cannot serve them now (git mode off, closed, a host marked dead, the connector being deleted, a read
        fetch of the repository that failed recently, a failed or slow fetch): the caller reads them by REST. Concurrent
        misses of a repository share one fetch, a read waits at most ``READ_FETCH_S``, and the fetch teaches the cost
        model nothing."""
        wanted = {sha: paths for sha, paths in members.items() if is_sha(sha)}
        if not wanted or self._closed or not await self.enabled() or self._closed:  # closed while the probe ran
            return False
        key = self.key_of(repo.id)
        lease = await self._lease(key)
        if lease is None:
            return False
        if self._closed:  # close() ran while the gate checked: no fetch starts after it
            lease.release()
            return False
        try:
            dead = self._dead.get(key)
            if (dead and dead[0] > 0) or self._backing_off(key) or self.tombstones.exists(key.org_id, key.connector_id):
                return False
            self._repos[key] = repo
            loop = asyncio.get_running_loop()
            batch = self._next_read.get(key)
            if batch is None:
                batch = self._next_read[key] = _ReadBatch({}, loop.create_future(), loop.time())
            for sha, paths in wanted.items():
                batch.members.setdefault(sha, []).extend(paths)
            batch.joined_at = loop.time()
            if key not in self._reading:
                # the drain holds the lease until its last batch has been fetched, also when this read gives up or is cancelled
                drain = spawn_detached(self._drain_reads(key, lease), name="github-git-read-fetch")
                drain.add_done_callback(lambda task, held=lease: self._drain_ended(key, task, held))
                self._reading[key] = drain
                lease = None
            try:
                # shielded: a read that is cancelled or gives up leaves the fetch to the other reads waiting on it
                return await asyncio.wait_for(asyncio.shield(batch.done), READ_FETCH_S)
            except TimeoutError:
                return False
        finally:
            if lease is not None:
                lease.release()

    def _drain_ended(self, key: RepoKey, drain: asyncio.Future[None], lease: Lease) -> None:
        """What ``_drain_reads``' own ``finally`` does, also for a drain cancelled before its first step (its body never ran):
        the lease goes back, and the reads waiting on its batch go to REST at once instead of after ``READ_FETCH_S``."""
        lease.release()
        if self._reading.get(key) is drain:
            self._reading.pop(key)
            left = self._next_read.pop(key, None)
            if left is not None and not left.done.done():
                left.done.set_result(False)

    def _backing_off(self, key: RepoKey) -> bool:
        backoff = self._read_backoff.get(key)
        return backoff is not None and time.monotonic() < backoff[0]

    async def _drain_reads(self, key: RepoKey, lease: Lease) -> None:
        """Fetches the batches of ``key`` one at a time: misses that come during a fetch make the next one. Every batch's
        reads are answered, also when this is cancelled; a batch queued behind a fetch that failed goes to REST. ``lease``
        is held until the last batch is done."""
        batch: _ReadBatch | None = None
        try:
            if time.monotonic() - self._own_at >= _FOOTPRINT_FRESH_S:
                self._own = await self._footprint()  # for the disk budget of this run's fetches
            while (batch := await self._gathered(key)) is not None:
                ok = not self._backing_off(key) and await self._read_fetch(key, batch.members)
                batch.done.set_result(ok)
        finally:
            lease.release()
            self._reading.pop(key, None)
            for left in (batch, self._next_read.pop(key, None)):
                if left is not None and not left.done.done():
                    left.done.set_result(False)

    async def _gathered(self, key: RepoKey) -> _ReadBatch | None:
        """The next batch of ``key``, taken once no miss has joined it for ``READ_LINGER_S`` (at most ``READ_LINGER_MAX_S``
        after this began); None when no miss came within ``READ_LINGER_S``."""
        loop = asyncio.get_running_loop()
        began = loop.time()
        while True:
            batch = self._next_read.get(key)
            # a miss that joined while the last fetch ran counts from now: the reads that fetch released miss next
            quiet_at = max(batch.joined_at if batch is not None else began, began) + READ_LINGER_S
            wait = min(quiet_at, began + READ_LINGER_MAX_S) - loop.time()
            if wait <= 0:
                return self._next_read.pop(key, None)
            await asyncio.sleep(wait)

    async def _read_fetch(self, key: RepoKey, members: dict[str, list[str]]) -> bool:
        shas = tuple(sorted(members))
        reading = _OwnerFiles()
        token = _READ_OWNERS.set(reading)
        beating = spawn_detached(reading.beat_forever(), name="github-git-read-heartbeat")
        try:
            budget = self._measure()
            if budget.disk_bytes <= 0:
                return False
            plan = ChunkPlan(-1, shas, 0, fsize_bytes=budget.disk_bytes, unknown=len(shas), floor=PLATFORM_MAX_BLOB)
            result = await self.content.fetch_chunk(
                key, plan, stop=_ReadStop(self.tombstones, key, self._runs), budget=budget, members=members,
                limits=(READ_FETCH_S, READ_FETCH_S), observe=False,
            )
        except Exception as exc:  # local (a disk or repository error): the host is not to blame, so no back-off
            log_failure(logger, "github.git_sync.read_fetch_failed", exc, level=logging.WARNING, include_error_text=False)
            return False
        finally:
            beating.cancel()
            _READ_OWNERS.reset(token)
        # the next batch of this drain sizes its budget from ``_own``, which is measured once per drain
        self._own = (self._own[0] + result.disk_bytes, self._own[1] + result.disk_files)
        failure = result.failure
        shown = "none" if failure is None else f"{failure.kind}:{failure.detail}" if failure.detail else failure.kind
        logger.debug("github.git_sync.read_fetch failure=%s blobs=%d", shown, len(shas))
        if failure is None:
            self._read_backoff.pop(key, None)
        elif failure.kind in _HOST_FAILURES:
            self._back_off(key)
        return failure is None

    def _back_off(self, key: RepoKey) -> None:
        failures = self._read_backoff.get(key, (0.0, 0))[1] + 1
        wait = min(READ_FETCH_S * 2 ** min(failures - 1, 16), READ_BACKOFF_MAX_S)
        self._read_backoff[key] = (time.monotonic() + wait, failures)


async def _uncancelled[T](work: asyncio.Future[T]) -> T:
    """``work``'s result. A cancel of the caller still waits for ``work`` to end before it is raised: a thread's write
    cannot be cancelled, and what follows the cancel (a folder's removal) must not run beside it."""
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        await asyncio.wait({work})
        if not work.cancelled():
            work.exception()  # retrieved: the cancel is what the caller sees
        raise


def _tree_stats(path: Path) -> tuple[int, int]:
    """Bytes and file count under ``path`` (a worker thread runs this: it walks the tree)."""
    total = files = 0
    for base, _dirs, names in os.walk(path):
        for name in names:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(base, name)).st_size
                files += 1
    return total, files


def _status_of(rec: object) -> object:
    status = getattr(rec, "indexing_status", None)
    return getattr(status, "value", status)
