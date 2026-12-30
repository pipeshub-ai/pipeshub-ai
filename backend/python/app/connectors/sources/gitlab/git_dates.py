"""File dates of a GitLab project's code from its own history: one blobless history fetch and one ``git log`` walk.

The timestamp backfill (``ReposSync._run_code_file_timestamp_backfill``) asks this first. The history machinery is the
shared one (``github_teams.git_history.CommitHistory``: staging fetch, admission by disk and memory budget, the walk in a
worker thread, owner files for the sweeper); what is GitLab's lives here:

* the walk dates by the committer time (``%ct``, the API's ``committed_date``) and asks no merge flag (``DatesHost``): a merge
  lists no path, as in the API;
* the last-modified date is the newest commit that lists the path, the created date the oldest one (including a life before a
  delete and a re-add): the first commit at the current path, with no rename following;
* admission is priced from ``statistics.repository_size`` (bytes); with no size the first fetch is admitted but capped at the
  disk and memory budget, and the size it measured is kept (``GitLabCommitHistory._size_kb``);
* a raw git path reaches the stored spelling through an injected callable (raw git path bytes to stored spelling), so a non-UTF-8 name is matched
  through the listing's id map instead of being dropped;
* when git cannot be used, the per-file API path runs under a call budget with a page cap, and what it cannot date is retried
  with backoff (``DateFallback``, ``UndatedBackoff``).

Everything read from the repository is hostile: only path names are read (``-z``), nothing is checked out, no blob is read.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal

from app.connectors.core.base.content_cache.content_fetch import GitRemote
from app.connectors.core.base.content_cache.git_host import classify_git_failure
from app.connectors.core.base.content_cache.git_spawn import tree_size
from app.connectors.core.base.content_cache.tombstone import default_cache_root
from app.connectors.sources.github_teams import git_history
from app.connectors.sources.github_teams.git_history import CommitHistory

from .git_destination import GitDestination, GitDestinationRefused, client_rule

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping
    from pathlib import Path

    from app.connectors.core.base.content_cache.types import Budget, RepoKey
    from app.connectors.sources.github_teams.git_sync import GitSync
    from harness_core.repos import git_cli

logger = logging.getLogger(__name__)

GITLAB_BASIC_USER: Final = "oauth2"
MODE_ENV: Final = "GITLAB_GIT_MODE"  # "auto" (the default), "git", "api" (git off: the per-file API path dates everything)
FALLBACK_PAGE_CAP: Final = 5  # pages of 100 commits read per file for its oldest commit on the API path
FALLBACK_CALLS_PER_MINUTE: Final = 300  # the share of the account's API limit the per-file path may use
FALLBACK_MAX_WAIT_S: Final = 300.0  # a run waits at most this long for the call budget, then leaves the rest undated
# What ``git log`` takes, measured on gitlab.com on 17 Dec 2026 (peak RSS of the git child, which counts the pack pages it reads):
# django, history 51.1 MB on disk -> 165 MB; kubernetes, 241.9 MB -> 371 MB. A line through both: 110 MB + 1.1 x the history's bytes
# (166 and 376). The history is priced by ``statistics.repository_size`` x 338 B/KB before it is fetched (which overstates it about
# twice: django 96 MB for 51 MB, k8s 457 MB for 242 MB) and by what it holds after.
_WALK_BASE_BYTES: Final = 110 * 1024 * 1024
_WALK_PER_HISTORY_BYTE: Final = 1.1
# With no ``repository_size`` (a token that is no member of the project gets no statistics) and no measured size, the first fetch is
# priced as a history of this size, within the disk and memory budgets; the size it really measures prices every later run.
_UNSIZED_HISTORY_BYTES: Final = 256 * 1024 * 1024
REPACK_AFTER_PACKS: Final = 20  # a kept history gains a pack per fetch: past this many it is repacked into one
STALL_RUNS_BEFORE_API: Final = 2  # runs in a row that gave no dates and no lasting verdict (a cancel, a backed-off fetch): then the API
MAX_BACKOFF_EXPONENT: Final = 5  # undated files: 1, 3, 7, 15, 31 runs skipped, then 31 again



# -- the fold --------------------------------------------------------------------------------------------------------------
def utf8_to_stored(wanted: Collection[str]) -> Callable[[bytes], str | None]:
    """The default raw-path map: a raw name that is valid UTF-8 and is a wanted path is its own stored spelling. A name that
    is not valid UTF-8 matches nothing here: the project's listing gives its stored spelling (``GitLabDates.dates_for``'s
    ``to_stored``)."""
    known = set(wanted)

    def to_stored(raw: bytes) -> str | None:
        try:
            path = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
        return path if path in known else None

    return to_stored


def fold_dates(
    sightings: Iterable[tuple[int | None, bytes]], wanted: Collection[str], to_stored: Callable[[bytes], str | None],
) -> dict[str, tuple[int, int]]:
    """``{stored path: (created_ms, updated_ms)}`` of the ``wanted`` paths from the walk's sightings (newest commit first): the
    newest commit that lists a path dates its last change, the oldest its creation. A commit whose date git cannot read dates
    nothing; a raw name ``to_stored`` does not know, or a stored path nobody asked about, is left out."""
    want = set(wanted)
    dates: dict[str, tuple[int, int]] = {}
    for when, raw in sightings:
        if when is None:
            continue
        path = to_stored(raw)
        if path is None or path not in want:
            continue
        seen = dates.get(path)
        dates[path] = (when * 1000, seen[1] if seen is not None else when * 1000)
    return dates


# -- the host --------------------------------------------------------------------------------------------------------------
class DatesHost:
    """GitLab as the shared history code sees it: ``<base>/<full path>.git``, Basic user ``oauth2``, the committer date, no merge
    flag. (The listing slice's ``GitLabHost`` is the same description; the connector passes that one in when it has it.)"""

    connector_type = "gitlab"
    basic_user = GITLAB_BASIC_USER
    date_format = "%ct"
    merge_flag: tuple[str, ...] = ()

    def __init__(self, base: Callable[[], str], renew: Callable[[], Awaitable[str | None]] | None = None) -> None:
        self._base, self._renew = base, renew

    def url_for(self, repo: str) -> str:
        return f"{self._base().rstrip('/')}/{repo}.git"

    def classify(self, stderr: str, returncode: int | None = None, *, hit_file_limit: bool = False) -> git_cli.GitFailure:
        return classify_git_failure(stderr, returncode, hit_file_limit=hit_file_limit)

    async def refresh_token(self, token_at_entry: str | None) -> str | None:
        if self._renew is None:
            return None
        fresh = await self._renew()
        return fresh if fresh and fresh != token_at_entry else None


def gitlab_history_sync(base: type[GitSync], gitlab_base: Callable[[], str]) -> type[GitSync]:
    """The shared git machinery, signed in as GitLab's listing is: the same account and auth type make the same access stamp, so the
    history and the listing share the cache instead of each taking it from the other as a new account."""
    from app.connectors.sources.gitlab import git_sync as gl

    class GitLabHistorySync(base):  # type: ignore[valid-type,misc]
        _login_tried = 0.0

        def _account_resolved(self) -> bool:
            return getattr(self.c, "_token_account_id", None) is not None

        def _account_key(self) -> str:
            return gl.account_key(gitlab_base(), getattr(self.c, "_token_account_id", None), str(self.c.connector_id))

        async def _retry_login(self) -> None:
            read = getattr(self.c, "_read_token_account", None)
            now = time.monotonic()
            if not callable(read) or now - self._login_tried < gl.ACCESS_RECHECK_S:
                return
            self._login_tried = now
            with contextlib.suppress(Exception):
                result = read()
                if asyncio.iscoroutine(result):
                    await result

        async def _stamp_auth(self) -> str | None:
            try:
                config = await self.c.config_service.get_config(f"/services/connectors/{self.c.connector_id}/config", raise_on_error=True)
            except Exception:
                return None
            auth = config.get("auth") if isinstance(config, dict) else None
            kind = auth.get("authType") if isinstance(auth, dict) else None
            return kind if isinstance(kind, str) and kind.strip() else None

    return GitLabHistorySync


# -- the history -----------------------------------------------------------------------------------------------------------
_TO_STORED: contextvars.ContextVar[Callable[[bytes], str | None] | None] = contextvars.ContextVar("gitlab_dates_to_stored", default=None)


@dataclass(frozen=True, slots=True)
class RepoRef:
    """What ``CommitHistory`` asks of a repository: its id and full path (the history's remote is built from the path)."""

    id: int
    full_name: str


class GitLabCommitHistory(CommitHistory):
    """``CommitHistory`` with GitLab's size source, memory price, path matching, log events and the learned size of a repository."""

    event_prefix = "gitlab.commit_history"

    def __init__(self, git: GitSync) -> None:
        super().__init__(git)
        self._size_bytes: dict[RepoKey, int] = {}  # ``statistics.repository_size`` the caller read for the project, in bytes
        self._learned_kb: dict[RepoKey, float] = {}  # the size a completed fetch measured (history.git on disk)
        self.capped: set[RepoKey] = set()  # repositories whose last fetch was admitted without a size

    def note_size(self, key: RepoKey, size_bytes: int | None) -> None:
        """The project's ``statistics.repository_size`` (bytes), or None when GitLab did not give one."""
        if size_bytes is None or isinstance(size_bytes, bool) or size_bytes <= 0:
            self._size_bytes.pop(key, None)
        else:
            self._size_bytes[key] = int(size_bytes)

    def _size_kb(self, repo: Any, key: RepoKey, budget: Budget) -> float | None:  # noqa: ANN401
        """The size that prices the fetch, in the KB the shared code counts in. ``repository_size`` is in bytes (GitHub's ``size``
        is KB). With none, the size a finished fetch measured; with neither, the first fetch is admitted as a history of
        ``_UNSIZED_HISTORY_BYTES`` (less when the disk or memory budget is smaller: the fetch is aborted above the disk budget by its
        file-size limit) and the size it measures is kept."""
        size = self._size_bytes.get(key)
        if size is not None:
            self.capped.discard(key)
            return size / 1024.0
        learned = self._learned_kb.get(key)
        if learned is not None:
            self.capped.discard(key)
            return learned
        per_kb = git_history._BYTES_PER_KB
        by_disk = budget.disk_bytes * 0.9 / per_kb
        by_memory = (budget.mem_anon_bytes + budget.mem_committed) * 0.9 / (
            max(git_history._FETCH_ANON_BYTES_PER_KB, _WALK_PER_HISTORY_BYTE * per_kb)
        )
        self.capped.add(key)
        return max(1.0, min(_UNSIZED_HISTORY_BYTES / per_kb, by_disk, by_memory))

    def _expected_anon(self, size_kb: float, held: int, *, whole: bool) -> int:
        """The memory the fetch and walk are admitted for: the larger of the fetch's (a first fetch only) and the ``git log`` walk's,
        which is priced from the history it reads (``_WALK_BASE_BYTES`` + ``_WALK_PER_HISTORY_BYTE`` x its bytes)."""
        history_bytes = float(held) if held > 0 and not whole else size_kb * git_history._BYTES_PER_KB
        walk = _WALK_BASE_BYTES + _WALK_PER_HISTORY_BYTE * history_bytes
        fetch = size_kb * git_history._FETCH_ANON_BYTES_PER_KB if whole else 0.0
        return int(max(walk, fetch))

    def _fold(self, sightings: Iterable[tuple[int | None, bytes]], paths: Collection[str]) -> dict[str, tuple[int, int]]:
        injected, plain = _TO_STORED.get(), utf8_to_stored(paths)
        if injected is None:
            return fold_dates(sightings, paths, plain)
        return fold_dates(sightings, paths, lambda raw: injected(raw) or plain(raw))

    async def commit_dates(  # type: ignore[override]
        self, repo: Any, head_sha: str, paths: Collection[str], *, to_stored: Callable[[bytes], str | None] | None = None,  # noqa: ANN401
    ) -> dict[str, tuple[int, int]] | None:
        token = _TO_STORED.set(to_stored)
        try:
            return await super().commit_dates(repo, head_sha, paths)
        finally:
            _TO_STORED.reset(token)

    async def _fetch(self, repo: Any, key: RepoKey, head_sha: str, size_kb: float, run: Any, ticket: str) -> bool:  # noqa: ANN401
        ok = await super()._fetch(repo, key, head_sha, size_kb, run, ticket)
        if ok:
            history = git_history.layout.history_dir(self._git.cache_root, key)
            await self._repack_when_many(history)
            held = await asyncio.to_thread(tree_size, history)
            if held > 0:
                self._learned_kb[key] = held / git_history._BYTES_PER_KB
        return ok

    async def _repack_when_many(self, history: Path) -> None:
        """Every fetch adds a pack to the kept history; past ``REPACK_AFTER_PACKS`` they are put into one (and what a force push
        dropped goes with the repack). A failed repack leaves the packs as they are: the history still reads."""
        try:
            packs = await asyncio.to_thread(lambda: len(list((history / "objects" / "pack").glob("*.pack"))))
            if packs > REPACK_AFTER_PACKS:
                await self._local(history, "--git-dir", str(history), "repack", "-a", "-d", "-q", "--no-write-bitmap-index", "--filter=blob:none")  # promisor packs are only repacked with the filter
                logger.info("%s", self._event("repacked"), extra={"packs": packs})
        except Exception as exc:
            logger.warning("%s error_class=%s", self._event("repack_failed"), type(exc).__name__)


# -- what a failed history means ---------------------------------------------------------------------------------------------
Action = Literal["git", "defer", "api"]


def action_for(failure: git_cli.GitFailure | None) -> Action:
    """The row of the table "when git cannot be used" for a history that gave no dates. A rate limit and any transient class wait
    for the next run (no API storm); a refusal that lasts (401 after a renewal, 403, 404, a host that ignores the filter, a SHA-256
    repository, the disk or memory budget, git off) takes the per-file API path under the call budget."""
    if failure is None:
        return "api"
    kind, detail = failure.kind, failure.detail
    if kind == "http_status" and detail == "429":
        return "defer"
    if kind in {"auth", "not_found", "object_format", "filter_ignored", "not_our_ref"}:
        return "api"
    if kind in {"disk", "memory", "admission"} and detail in {"budget", "alone"}:
        return "api"
    return "defer"


@dataclass(slots=True)
class DateOutcome:
    action: Action  # "git": the walk ran; "defer": no dates this run; "api": the per-file path may date what is undated
    dates: dict[str, tuple[int, int]] = field(default_factory=dict)
    reason: str = ""
    failure: git_cli.GitFailure | None = None  # why the history fetch gave no dates (a refusal drops the project's copy)


# -- the per-file path -------------------------------------------------------------------------------------------------------
class CallBudget:
    """The API calls the per-file path may spend: ``per_minute`` in any sliding minute. ``take`` waits for room, but a run waits
    at most ``max_wait_s`` in all: past that the run stops and leaves the rest undated (they are retried, ``UndatedBackoff``)."""

    def __init__(
        self, per_minute: int = FALLBACK_CALLS_PER_MINUTE, max_wait_s: float = FALLBACK_MAX_WAIT_S,
        *, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.per_minute, self.max_wait_s = per_minute, max_wait_s
        self._clock, self._sleep = clock, sleep
        self._stamps: list[float] = []
        self._waited = 0.0

    def new_run(self) -> None:
        self._waited = 0.0

    def spend(self, calls: int) -> None:
        """Counts calls already made (a page walk makes up to ``FALLBACK_PAGE_CAP`` of them for one file)."""
        now = self._clock()
        self._stamps.extend([now] * max(0, calls))

    async def take(self, calls: int = 1) -> bool:
        while True:
            now = self._clock()
            self._stamps = [t for t in self._stamps if now - t < 60.0]
            if len(self._stamps) + calls <= self.per_minute:
                self._stamps.extend([now] * calls)
                return True
            wait = 60.0 - (now - self._stamps[0]) + 0.01
            if self._waited + wait > self.max_wait_s:
                return False
            self._waited += wait
            await self._sleep(wait)


class UndatedBackoff:
    """Files that stay undated never block a run: the per-file path skips the next 1, 3, 7, ... 31 runs of a project after each
    run that left some undated, and starts again from nothing once a run leaves none."""

    def __init__(self) -> None:
        self._state: dict[int, list[int]] = {}  # project id -> [runs still skipped, runs in a row that left some undated]

    def due(self, project_id: int) -> bool:
        state = self._state.get(project_id)
        if state is None or state[0] <= 0:
            return True
        state[0] -= 1
        return False

    def record(self, project_id: int, left: int) -> None:
        if left <= 0:
            self._state.pop(project_id, None)
            return
        fails = (self._state.get(project_id) or [0, 0])[1] + 1
        self._state[project_id] = [2 ** min(fails, MAX_BACKOFF_EXPONENT) - 1, fails]


# -- the orchestrator ------------------------------------------------------------------------------------------------------
class GitLabDates:
    """One connector's file dates: the history walk, then (only when git cannot be used) the budgeted per-file path."""

    def __init__(
        self,
        repos: Any,  # noqa: ANN401  (``ReposSync``: only ``.c`` is read)
        *,
        host: Any = None,  # noqa: ANN401  (a ``GitHost``; the listing slice's ``GitLabHost`` when the connector has one)
        git: GitSync | None = None,
        cache_root: Path | None = None,
        git_bin: str | None = None,
        ca_file: str | None = None,
        base_url: str | None = None,
        environ: Mapping[str, str] | None = None,
        budget: CallBudget | None = None,
    ) -> None:
        self.r = repos
        self.budget = budget or CallBudget()
        self.backoff = UndatedBackoff()
        self._base_override = base_url
        self.host = host or DatesHost(self._base, self._renew)
        self._last_action: dict[int, Action] = {}
        self._last_reason: dict[int, str] = {}
        self._stalled: dict[int, int] = {}  # project id -> runs in a row that gave no dates and no lasting verdict
        self._git = git
        self._history: GitLabCommitHistory | None = None
        self._cache_root, self._git_bin, self._ca_file = cache_root, git_bin, ca_file
        self._environ = dict(os.environ if environ is None else environ)
        self.destination = GitDestination(self._base, lambda: client_rule(self.c))

    @property
    def git(self) -> GitSync:
        """The shared git cache machinery, built on first use (the per-file path never needs it)."""
        if self._git is None:
            from app.connectors.sources.github_teams import git_sync as gs

            env = dict(self._environ)
            env[gs.MODE_ENV] = (env.get(MODE_ENV) or "auto").strip().lower()
            self._git = gitlab_history_sync(gs.GitSync, self._base)(
                self.r, cache_root=self._cache_root or default_cache_root(), git_bin=self._git_bin, ca_file=self._ca_file, environ=env,
                remote_for=lambda r: GitRemote(
                    self.host.url_for(r.full_name), self._token(), self.host.basic_user, resolve=self.destination.pinned(),
                ),
                host=self.host,
            )
        return self._git

    @property
    def history(self) -> GitLabCommitHistory:
        if self._history is None:
            self._history = GitLabCommitHistory(self.git)
        return self._history

    # plumbing: the same reads the listing slice makes of the connector
    @property
    def c(self) -> Any:  # noqa: ANN401
        return self.r.c

    def _base(self) -> str:
        return (self._base_override or self.c._gitlab_base_url).rstrip("/")

    def _token(self) -> str | None:
        with contextlib.suppress(Exception):
            token = self.c.external_client.get_client().get_token()
            if isinstance(token, str) and token:
                return token
        token = getattr(self.c.data_source, "token", None)
        return token if isinstance(token, str) and token else None

    async def _renew(self) -> str | None:
        if not await self.c.runtime.force_refresh_oauth_token():
            return None
        return self._token()

    async def close(self) -> None:
        if self._git is not None:
            await self._git.close()

    # the walk
    async def dates_for(
        self,
        project_id: int,
        project_path: str,
        head_sha: str,
        paths: Collection[str],
        *,
        size_bytes: int | None = None,
        to_stored: Callable[[bytes], str | None] | None = None,
    ) -> DateOutcome:
        """Dates of ``paths`` (stored spellings) at ``head_sha`` from the project's history, or what the run does instead.

        ``size_bytes``: ``statistics.repository_size`` of the project (None: unknown, the first fetch is capped by the budget).
        ``to_stored``: the listing's map from git's raw path bytes to the stored spelling (a non-UTF-8 name); a name it does not know
        is read as valid UTF-8 (itself) or left undated. No call to the API is made here."""
        if self._token() is None:
            return DateOutcome("api", reason="no_token")
        try:
            await self.destination.check()
        except GitDestinationRefused as refused:
            # Not an address git may reach: the per-file path, whose client checks each request, dates what it can.
            return DateOutcome("api", reason=refused.cause)
        key = self.git.key_of(project_id)
        self.history.note_size(key, size_bytes)
        repo = RepoRef(project_id, project_path)
        try:
            dates = await self.history.commit_dates(repo, head_sha, paths, to_stored=to_stored)
        except asyncio.CancelledError:
            # the next sync cancels the backfill: a fetch longer than the gap between two syncs would never finish
            self._stalled[project_id] = self._stalled.get(project_id, 0) + 1
            raise
        if dates is not None:
            self._last_action.pop(project_id, None)
            self._stalled.pop(project_id, None)
            return DateOutcome("git", dates)
        failure = self.history.outcome.get(key)
        if failure is None:
            if self.history._walked.get(key) == head_sha:
                return DateOutcome("git", {}, reason="already_walked")
            return DateOutcome("api", reason="git_unavailable")
        if failure.kind == "other" and failure.detail == "skipped":
            # a failed fetch backs off: the verdict (and the reason, a rate limit stays one) of the failure stands
            action = self._last_action.get(project_id, "defer")
            reason = self._last_reason.get(project_id, f"{failure.kind}:{failure.detail}")
        else:
            action = action_for(failure)
            reason = f"{failure.kind}:{failure.detail}"
        self._last_action[project_id] = action
        self._last_reason[project_id] = reason
        if action == "defer" and reason != "http_status:429":
            # a rate limit waits (no API storm). Any other wait without a lasting verdict (a fetch cancelled again and again, a
            # backed-off one) is not allowed to leave a project undated for good: after a few runs the per-file path, under its
            # budget, dates what it can, as it did before git was asked
            self._stalled[project_id] = self._stalled.get(project_id, 0) + 1
            if self._stalled[project_id] >= STALL_RUNS_BEFORE_API:
                return DateOutcome("api", reason=f"stalled:{reason}", failure=failure)
        return DateOutcome(action, reason=reason, failure=failure)

    def mark_walked(self, project_id: int, project_path: str, head_sha: str) -> None:
        """Every date the walk gave has been written: the next backfill at this head does not walk again."""
        self.history.mark_walked(RepoRef(project_id, project_path), head_sha)  # type: ignore[arg-type]


__all__ = [
    "FALLBACK_PAGE_CAP",
    "CallBudget",
    "DateOutcome",
    "DatesHost",
    "GitLabCommitHistory",
    "GitLabDates",
    "UndatedBackoff",
    "action_for",
    "fold_dates",
    "utf8_to_stored",
]
