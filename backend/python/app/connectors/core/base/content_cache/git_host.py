"""What differs between code hosts that serve the cache over git smart HTTP: the one place a connector says it.

A ``GitHost`` is handed to the shared git code by the connector that uses it. It names the Basic user the token is sent
under, builds the repository's URL, classifies git's failures, and gives the two ``git log`` details that differ between
hosts (the date field and the merge flag). It also renews an access token that the host refused. Everything else (the
spawn chain, the listing repository, the chunked blob fetches, the ledgers) is the same for every host; learned rates and
the owed-calls ledger are kept per ``connector_type`` so one host's measurements never steer another's.

Classification reads git's own lines. A ``remote:`` line is text the host wrote: it never decides a class
(``git_cli.without_remote_lines``). 401 and 403 are kept apart (a 401 may be renewed, a 403 never): both are ``auth``
failures, told by ``detail``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Final, Protocol, runtime_checkable

from app.connectors.core.base.content_cache.git_spawn import DEFAULT_BASIC_USER
from harness_core.repos import git_cli

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

# The id git gives the tree with no entries: a branch whose head has this tree is proved empty.
EMPTY_TREE: Final = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"

AUTH_UNAUTHORIZED: Final = "401"
AUTH_FORBIDDEN: Final = "403"

# git quotes the repository URL in its own lines (``fatal: unable to access '<url>': ...``). A project path is chosen by its
# owner, so a word in it ("authentication", "redirect", "tls") must never decide the class: the quoted span is removed first.
_QUOTED = re.compile(r"'[^'\n]*'")
_STATUS_403 = re.compile(r"returned error: 403")
_STATUS_401 = re.compile(r"returned error: 401|could not read username|authentication failed")


def classify_git_failure(stderr: str, returncode: int | None = None, *, hit_file_limit: bool = False) -> git_cli.GitFailure:
    """``git_cli.classify_failure`` with the ``auth`` class told apart: ``GitFailure("auth", "401")`` (no credentials, or
    refused ones: renewable) and ``GitFailure("auth", "403")`` (the account may not read this: never renewed). The others are
    unchanged: ``not_found`` for ``fatal: repository '...' not found`` (a 404 has no status line), ``http_status`` with ``429``
    for a rate limit, ``not_our_ref`` for a commit the host no longer has."""
    stderr = _QUOTED.sub("''", git_cli.without_remote_lines(stderr))
    failure = git_cli.classify_failure(stderr, returncode, hit_file_limit=hit_file_limit)
    if failure.kind != "auth":
        return failure
    text = stderr.lower()
    if _STATUS_403.search(text) and not _STATUS_401.search(text):
        return git_cli.GitFailure("auth", AUTH_FORBIDDEN)
    return git_cli.GitFailure("auth", AUTH_UNAUTHORIZED)


def is_unauthorized(failure: git_cli.GitFailure | None) -> bool:
    """A 401: the one failure a token renewal can cure."""
    return failure is not None and failure.kind == "auth" and failure.detail != AUTH_FORBIDDEN


def is_forbidden_or_missing(failure: git_cli.GitFailure | None) -> bool:
    """A 403 or a 404: this account cannot read this repository over git (its cache is dropped, nothing is removed)."""
    return failure is not None and (failure.kind == "not_found" or (failure.kind == "auth" and failure.detail == AUTH_FORBIDDEN))


@runtime_checkable
class GitHost(Protocol):
    """One code host as the shared git code sees it."""

    connector_type: str  # "github", "gitlab": the namespace of learned rates and the owed-calls ledger
    basic_user: str  # the Basic user the access token is sent under
    date_format: str  # ``git log --format`` field of a file's date: "%at" (author) or "%ct" (committer)
    merge_flag: tuple[str, ...]  # ``git log`` arguments that decide how a merge shows its paths
    drops_cache_on_refusal: bool  # a 403, a 404, or a 401 a renewal did not cure removes that repository's local copy

    def url_for(self, repo: str) -> str:
        """The https URL of the repository named ``repo`` (its full path), ending in ``.git``."""
        ...

    def classify(self, stderr: str, returncode: int | None = None, *, hit_file_limit: bool = False) -> git_cli.GitFailure:
        """The class of a failed git command."""
        ...

    async def refresh_token(self, token_at_entry: str | None) -> str | None:
        """After a 401: renew the access token. ``token_at_entry`` is the token the failed git process was spawned with. An
        OAuth host renews once for all callers (single flight) and does nothing when the stored token is no longer
        ``token_at_entry`` (another caller already renewed it); a host with a token that cannot be renewed (a personal access
        token) returns None. Returns the token to retry with, or None when there is none."""
        ...


@dataclass(frozen=True, slots=True)
class GitHubHost:
    """GitHub (and GitHub Enterprise Server): ``x-access-token``, the author date, merges show a path only when they differ
    from every parent. ``base`` is read at each call: the web base the connector resolved (it can be an admin's setting)."""

    base: Callable[[], str]
    connector_type: str = "github"
    basic_user: str = DEFAULT_BASIC_USER
    date_format: str = "%at"
    merge_flag: tuple[str, ...] = ("--diff-merges=c",)
    drops_cache_on_refusal: bool = False  # GitHub keeps the copy it has: a transient refusal must not cost a re-fetch

    def url_for(self, repo: str) -> str:
        return f"{self.base()}/{repo}.git"

    def classify(self, stderr: str, returncode: int | None = None, *, hit_file_limit: bool = False) -> git_cli.GitFailure:
        # GitHub keeps the one ``auth`` class (its token cannot be renewed here, so 401 and 403 are handled alike).
        return git_cli.classify_failure(stderr, returncode, hit_file_limit=hit_file_limit)

    async def refresh_token(self, token_at_entry: str | None) -> str | None:
        return None


@dataclass(frozen=True, slots=True)
class RefreshOnce:
    """The 401 rule in one place: ``attempt(token)`` runs a git command with that token. A 401 renews the token through the
    host once and runs it again; a second 401, a failed renewal or a host with nothing to renew counts (the caller treats the
    result as a refusal). A 403 or any other failure is returned as it is: it never renews anything."""

    host: GitHost

    async def run[T](
        self, token: str | None, attempt: Callable[[str | None], Awaitable[tuple[T, git_cli.GitFailure | None]]]
    ) -> tuple[T, git_cli.GitFailure | None, bool]:
        """``(result, failure, renewed)``: the last attempt's result and failure, and whether a renewal ran."""
        result, failure = await attempt(token)
        if not is_unauthorized(failure):
            return result, failure, False
        try:
            fresh = await self.host.refresh_token(token)
        except Exception:
            return result, failure, True
        if not fresh or fresh == token:
            return result, failure, bool(fresh)
        result, failure = await attempt(fresh)
        return result, failure, True


__all__ = [
    "AUTH_FORBIDDEN",
    "AUTH_UNAUTHORIZED",
    "EMPTY_TREE",
    "GitHost",
    "GitHubHost",
    "RefreshOnce",
    "classify_git_failure",
    "is_forbidden_or_missing",
    "is_unauthorized",
]
