"""The shared git cache serves more than one code host: what is host-neutral and what each host says.

Namespaced learned state and owed-calls ledger, the failure classifier over recorded stderr, per-connector idle age in the
sweeper, cache access keyed by the account, the per-host date format and merge flag, and the 401 rule (one renewal, one
retry; a 403 never renews).
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from app.connectors.core.base.content_cache import layout, learned
from app.connectors.core.base.content_cache.access import CacheAccess, access_stamp
from app.connectors.core.base.content_cache.content_fetch import (
    ChunkResult,
    ContentCache,
    GitRemote,
)
from app.connectors.core.base.content_cache.git_host import (
    GitHubHost,
    RefreshOnce,
    classify_git_failure,
    is_forbidden_or_missing,
    is_unauthorized,
)
from app.connectors.core.base.content_cache.rss_ledger import FittedRss, RssModel
from app.connectors.core.base.content_cache.size_budget import ChunkPlan
from app.connectors.core.base.content_cache.source_choice import (
    ObservedRates,
    OwedLedger,
    ledger_key,
    ledger_root,
)
from app.connectors.core.base.content_cache.sweeper import Sweeper
from app.connectors.core.base.content_cache.types import Budget, RepoKey
from app.connectors.sources.github_teams.git_history import (
    fold_dates,
    iter_log_paths,
    log_args,
)
from app.connectors.sources.github_teams.git_source import FetchResult, GitFetchRunner
from harness_core.repos import git_cli
from tests.support.config_double import bridge_cas_class
from tests.support.git_host import git
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.connectors.core.base.content_cache.lifecycle import StopSignal

NOW = 2_000_000_000.0
KEY = RepoKey("o1", "c1", "r1")


@bridge_cas_class  # the code writes with update_config; the fake keeps what it saved
class KV:
    def __init__(self) -> None:
        self.data: dict[str, Any] = {}

    async def get_config(self, key: str, default: Any = None, **_kw: Any) -> Any:  # noqa: ANN401
        return self.data.get(key, default)

    async def set_config(self, key: str, value: Any, **_kw: Any) -> bool:  # noqa: ANN401
        self.data[key] = value
        return True

    async def delete_config(self, key: str) -> bool:
        return self.data.pop(key, None) is not None

    async def list_keys_in_directory(self, directory: str) -> list[str]:
        return [k for k in self.data if k.startswith(directory)]


@dataclass(frozen=True)
class FakeHost:
    """A second host: another type, user, URL shape, date field and merge flag."""

    connector_type: str = "fakehost"
    basic_user: str = "fake-user"
    date_format: str = "%ct"
    merge_flag: tuple[str, ...] = ()
    drops_cache_on_refusal: bool = True
    renewed_to: str | None = None

    def url_for(self, repo: str) -> str:
        return f"https://fake.example/{repo}.git"

    def classify(self, stderr: str, returncode: int | None = None, *, hit_file_limit: bool = False) -> git_cli.GitFailure:
        return classify_git_failure(stderr, returncode, hit_file_limit=hit_file_limit)

    async def refresh_token(self, token_at_entry: str | None) -> str | None:
        return self.renewed_to


# -- learned state and owed calls are per connector type ---------------------------------------------------------------
async def test_namespaced_state() -> None:
    kv = KV()
    boot = RssModel(1, 1, 1)
    a_rates = ObservedRates()
    a_rates.observe("listing_s", 11.0)
    b_rates = ObservedRates()
    b_rates.observe("listing_s", 99.0)
    await learned.save(kv, "org1", "acct", a_rates, FittedRss(boot), "github")
    await learned.save(kv, "org1", "acct", b_rates, FittedRss(boot), "fakehost")
    assert len(kv.data) == 2 and len({k.split("/")[3] for k in kv.data}) == 2
    got_a, _, _ = await learned.load(kv, "org1", "acct", boot, "github")
    got_b, _, _ = await learned.load(kv, "org1", "acct", boot, "fakehost")
    assert got_a.to_dict()["listing_s"] == [11.0] and got_b.to_dict()["listing_s"] == [99.0]
    assert (await learned.load(KV(), "org1", "acct", boot, "third"))[0].to_dict().get("listing_s") in (None, [])
    # the owed-calls ledger: one host's owed calls are not the other's on the same account name
    ledgers = {t: OwedLedger(kv, org_id="o1", connector_id=f"c-{t}", connector_type=t) for t in ("github", "fakehost")}
    await ledgers["github"].write("acct", RepoKey("o1", "c-github", "r1"), 40, persisted=False)
    await ledgers["fakehost"].write("acct", RepoKey("o1", "c-fakehost", "r1"), 7, persisted=False)

    async def pending(_key: RepoKey) -> int:
        return 0

    assert await ledgers["github"].sum_for_account("acct", "o1", pending) == 40
    assert await ledgers["fakehost"].sum_for_account("acct", "o1", pending) == 7
    assert ledger_key("acct", RepoKey("o1", "c", "r"), "github").startswith(ledger_root("github") + "/")
    assert ledger_root("github") != ledger_root("fakehost")
    # the default keeps GitHub's keys where they were
    assert learned.learned_key("org1", "acct") == "/services/connectors/github/learned/org1/acct"
    assert ledger_key("acct", RepoKey("o1", "c", "r")) == "/services/connectors/github/owed/acct/o1/c/r"


# -- the classifier over what git printed (recorded on gitlab.com, 16 Dec 2026, and the review probes) --------------------
URL = "https://gitlab.com/group/project.git"
RECORDED = [
    ("bad token", "error: unable to read askpass response from '/bin/false'\nfatal: could not read Username for 'https://gitlab.com': terminal prompts disabled\n", 128, ("auth", "401")),
    ("401 status", f"fatal: unable to access '{URL}/': The requested URL returned error: 401\n", 128, ("auth", "401")),
    ("repository off", f"remote: You are not allowed to download code from this project.\nfatal: unable to access '{URL}/': The requested URL returned error: 403\n", 128, ("auth", "403")),
    ("unknown project", f"remote: The project you were looking for could not be found or you don't have permission to view it.\nfatal: repository '{URL}/' not found\n", 128, ("not_found", None)),
    ("rate limit", f"remote: Rate limit exceeded; see https://docs.gitlab.com/user/gitlab_com/rate_limits/ for more details\nfatal: unable to access '{URL}/': The requested URL returned error: 429\n", 128, ("http_status", "429")),
    ("gone commit", "fatal: remote error: upload-pack: not our ref 0123456789abcdef0123456789abcdef01234567\n", 128, ("not_our_ref", None)),
    ("server error", f"fatal: unable to access '{URL}/': The requested URL returned error: 502\n", 128, ("http_status", "502")),
    ("redirect", f"fatal: unable to access '{URL}/': The requested URL returned error: 301\n", 128, ("redirect", None)),
]


@pytest.mark.parametrize(("name", "stderr", "code", "want"), RECORDED, ids=[r[0] for r in RECORDED])
def test_classify_recorded_stderr(name: str, stderr: str, code: int, want: tuple[str, str | None]) -> None:
    got = classify_git_failure(stderr, code)
    assert (got.kind, got.detail) == want, name


def _u(path: str) -> str:
    return f"https://gitlab.com/{path}.git/"


VARIANTS = [
    ("basic access denied", f"remote: HTTP Basic: Access denied. If a password was provided for Git authentication, the password was incorrect.\nfatal: Authentication failed for '{_u('g/p')}'\n", ("auth", "401")),
    ("403 with a forged remote 401", f"remote: HTTP Basic: Access denied 401 could not read Username\nfatal: unable to access '{_u('g/p')}': The requested URL returned error: 403\n", ("auth", "403")),
    ("404 status", f"fatal: unable to access '{_u('g/p')}': The requested URL returned error: 404\n", ("not_found", None)),
    ("500", f"fatal: unable to access '{_u('g/p')}': The requested URL returned error: 500\n", ("http_status", "500")),
    ("proxy unreachable", f"fatal: unable to access '{_u('g/p')}': Failed to connect to proxy.example port 3128 after 2 ms: Couldn't connect to server\n", ("transport", None)),
    ("dns", f"fatal: unable to access '{_u('g/p')}': Could not resolve host: gitlab.com\n", ("transport", None)),
    ("rpc 502 mid-pack", "error: RPC failed; HTTP 502 curl 22 The requested URL returned error: 502\nfatal: expected flush after ref listing\n", ("http_status", "502")),
]
# git quotes the project path in its own lines; a path is chosen by its owner, so a word in it decides nothing
URL_WORDS = [
    ("429 on *authentication*", f"fatal: unable to access '{_u('acme/authentication-service')}': The requested URL returned error: 429\n", ("http_status", "429")),
    ("429 on *redirect*", f"fatal: unable to access '{_u('acme/url-redirect')}': The requested URL returned error: 429\n", ("http_status", "429")),
    ("404 on *authentication*", f"fatal: repository '{_u('acme/authentication-service')}' not found\n", ("not_found", None)),
    ("403 in a subgroup *redirect*", f"fatal: unable to access '{_u('acme/redirect/p')}': The requested URL returned error: 403\n", ("auth", "403")),
    ("502 on *tls-certs*", f"fatal: unable to access '{_u('acme/tls-certs')}': The requested URL returned error: 502\n", ("http_status", "502")),
    ("429 on *x-not-found*", f"fatal: unable to access '{_u('acme/x-not-found')}': The requested URL returned error: 429\n", ("http_status", "429")),
    ("401 on *redirect*", f"fatal: unable to access '{_u('acme/redirect')}': The requested URL returned error: 401\n", ("auth", "401")),
    ("401 at a host named *tls*", "fatal: could not read Username for 'https://tls.example': terminal prompts disabled\n", ("auth", "401")),
]


@pytest.mark.parametrize(("name", "stderr", "want"), [*VARIANTS, *URL_WORDS], ids=[v[0] for v in [*VARIANTS, *URL_WORDS]])
def test_classify_variants_and_url_words(name: str, stderr: str, want: tuple[str, str | None]) -> None:
    got = classify_git_failure(stderr, 128)
    assert (got.kind, got.detail) == want, f"{name}: {got}"


def test_a_misread_429_would_renew_and_drop() -> None:
    got = classify_git_failure(URL_WORDS[0][1], 128)
    assert not is_unauthorized(got) and not is_forbidden_or_missing(got), got


def test_github_defaults_are_unchanged() -> None:
    """What GitHub sent and stored before the host was a parameter, pinned as literals."""
    from app.connectors.core.base.content_cache import source_choice, sweeper
    from app.connectors.core.base.content_cache.git_spawn import fetch_env

    host = GitHubHost(lambda: "https://github.com")
    assert (host.connector_type, host.basic_user, host.date_format, host.merge_flag) == ("github", "x-access-token", "%at", ("--diff-merges=c",))
    assert host.url_for("o/r") == "https://github.com/o/r.git" and host.drops_cache_on_refusal is False
    assert log_args("a" * 40) == log_args("a" * 40, "%at", ("--diff-merges=c",))
    assert learned.learned_key("org-1", "acct-9") == "/services/connectors/github/learned/org-1/acct-9"
    assert source_choice.ledger_key("acct-9", RepoKey("org-1", "conn-2", "repo-3")) == "/services/connectors/github/owed/acct-9/org-1/conn-2/repo-3"
    assert sweeper.OWED_ROOT == "/services/connectors/github/owed"
    import base64

    env = fetch_env(Path("/h"), "https://github.com/o/r.git", "TOKEN123")
    decoded = [base64.b64decode(v.split()[-1]).decode() for k, v in env.items() if k.startswith("GIT_CONFIG_VALUE") and "Basic" in v]
    assert decoded == ["x-access-token:TOKEN123"]
    # GitHub keeps its one auth class, and nothing a refusal does removes its cache
    for text, kind in (("fatal: unable to access 'u': The requested URL returned error: 403", "auth"), ("fatal: repository 'u' not found", "not_found")):
        assert host.classify(text, 128) == git_cli.GitFailure(kind)


def test_a_remote_line_never_decides_the_class() -> None:
    """The host writes ``remote:`` lines: text there that reads like a 404 or a 403 steers nothing (git's own lines decide)."""
    forged = "remote: fatal: repository 'x' not found\nremote: The requested URL returned error: 403\nfatal: early EOF\n"
    assert classify_git_failure(forged, 128).kind == "other"
    # and git's own line wins over a forged one
    both = "remote: The requested URL returned error: 404\nfatal: unable to access 'u': The requested URL returned error: 403\n"
    assert classify_git_failure(both, 128) == git_cli.GitFailure("auth", "403")


def test_401_and_403_are_kept_apart_and_a_404_is_neither() -> None:
    f401, f403, f404 = (git_cli.GitFailure("auth", "401"), git_cli.GitFailure("auth", "403"), git_cli.GitFailure("not_found"))
    assert is_unauthorized(f401) and not is_unauthorized(f403) and not is_unauthorized(f404)
    assert is_forbidden_or_missing(f403) and is_forbidden_or_missing(f404) and not is_forbidden_or_missing(f401)
    # GitHub keeps its one ``auth`` class: its existing consumers read it as before
    assert GitHubHost(lambda: "https://github.com").classify("fatal: could not read Username for 'x'", 128) == git_cli.GitFailure("auth")


# -- another connector's repositories are not aged out by this connector's idle age -------------------------------------
async def test_sweeper_per_connector_idle_age(tmp_path: Path) -> None:
    a, b, c = RepoKey("o1", "cA", "r1"), RepoKey("o1", "cB", "r1"), RepoKey("o1", "cC", "r1")
    for key in (a, b, c):
        repo = layout.repo_dir(tmp_path, key)
        (repo / "content.git" / "objects" / "pack").mkdir(parents=True)
        for path in (repo, repo / "content.git", repo / "content.git" / "objects" / "pack"):
            os.utime(path, (NOW - 10_000, NOW - 10_000))

    async def live(_org: str, _connector: str) -> str:
        return "ACTIVE"

    # B's owner wrote its own, longer age; C's owner wrote none
    layout.idle_age_file(layout.connector_dir(tmp_path, "o1", "cB")).write_text("1000000", "ascii")
    await Sweeper(tmp_path, idle_repo_s=60.0, own=("o1", "cA")).run_once(NOW, live)
    assert not layout.repo_dir(tmp_path, a).exists(), "its own idle repository goes"
    assert layout.repo_dir(tmp_path, b).exists(), "removed inside another connector's idle age"
    assert layout.repo_dir(tmp_path, c).exists(), "removed although its owner never said it may be aged out"
    assert layout.idle_age_file(layout.connector_dir(tmp_path, "o1", "cA")).read_text("ascii") == "60.0"
    # B's sweeper, with a short age of its own, applies it to B only
    await Sweeper(tmp_path, idle_repo_s=5.0, own=("o1", "cB")).run_once(NOW, live)
    assert not layout.repo_dir(tmp_path, b).exists() and layout.repo_dir(tmp_path, c).exists()


# -- the cache belongs to the account, not to the token's value -----------------------------------------------------------
def test_cache_access_rule(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    access = CacheAccess(tmp_path)
    repo1, repo2 = RepoKey("o1", "c1", "r1"), RepoKey("o1", "c1", "r2")
    stamp = access_stamp("maya@gitlab.com", "OAUTH")
    # the very first look (nothing on disk yet) records whose cache this is
    assert access.check("o1", "c1", stamp)
    assert (layout.connector_dir(tmp_path, "o1", "c1") / ".access").read_text("ascii") == f"{stamp} settled"
    for key in (repo1, repo2):
        (layout.repo_dir(tmp_path, key) / "content.git").mkdir(parents=True)
    # an OAuth refresh changes the token, not the account or the configuration: the same stamp, the cache stays
    assert access_stamp("maya@gitlab.com", "OAUTH") == stamp != access_stamp("rita@gitlab.com", "OAUTH") != access_stamp("maya@gitlab.com", "PAT")
    assert access.check("o1", "c1", stamp)
    assert layout.repo_dir(tmp_path, repo1).exists()
    # another account: a repository another process uses stays and is named, the state is unsettled, the caller asks again
    other = access_stamp("rita@gitlab.com", "OAUTH")
    monkeypatch.setattr(CacheAccess, "_in_use", lambda _self, repo: repo.name == "r1")
    result = access.check("o1", "c1", other)
    assert not result and result.busy == frozenset({"r1"})
    assert layout.repo_dir(tmp_path, repo1).exists() and not layout.repo_dir(tmp_path, repo2).exists()
    assert (layout.connector_dir(tmp_path, "o1", "c1") / ".access").read_text("ascii") == f"{other} unsettled"
    monkeypatch.setattr(CacheAccess, "_in_use", lambda _self, _repo: False)
    assert access.check("o1", "c1", other)
    assert not layout.repo_dir(tmp_path, repo1).exists()
    # a 403 or a 404 drops that repository's cache only
    for key in (repo1, repo2):
        (layout.repo_dir(tmp_path, key) / "content.git").mkdir(parents=True)
    assert access.drop_repo(repo1)
    assert not layout.repo_dir(tmp_path, repo1).exists() and layout.repo_dir(tmp_path, repo2).exists()


# -- the date field and the merge flag are the host's -------------------------------------------------------------------
@needs_setpriv
def test_date_format_per_host(tmp_path: Path) -> None:
    repo = tmp_path / "w"
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    (repo / "f.txt").write_text("one\n")
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "one", cwd=repo, env={"GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z", "GIT_COMMITTER_DATE": "2021-06-01T00:00:00Z"})
    head = git("rev-parse", "HEAD", cwd=repo)

    def dated(host: Any) -> int:  # noqa: ANN401
        out = subprocess.run(
            ["git", "-C", str(repo), *log_args(head, host.date_format, host.merge_flag)[:-0 or None]], capture_output=True, check=True
        ).stdout
        return fold_dates(iter_log_paths([out]), ["f.txt"])["f.txt"][1]

    github, other = GitHubHost(lambda: "https://github.com"), FakeHost()
    assert github.date_format == "%at" and other.date_format == "%ct"
    assert dated(github) == 1577836800 * 1000, "GitHub dates a file by the author time"
    assert dated(other) == 1622505600 * 1000, "a host that says %ct is dated by the committer time"
    assert "--diff-merges=c" in log_args(head) and "--diff-merges=c" not in log_args(head, "%ct", ())
    assert "--format=%x01%ct" in log_args(head, "%ct", ())


@needs_setpriv
def test_the_merge_flag_changes_what_a_merge_dates(tmp_path: Path) -> None:
    """A merge that resolves a conflict changes the file itself: ``--diff-merges=c`` shows it at the merge, a host without the
    flag dates the file by the commit that last changed it on a branch."""
    repo = tmp_path / "m"
    repo.mkdir()
    git("init", "-q", "-b", "main", cwd=repo)
    (repo / "f.txt").write_text("base\n")
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "base", cwd=repo, env={"GIT_COMMITTER_DATE": "2020-01-01T00:00:00Z", "GIT_AUTHOR_DATE": "2020-01-01T00:00:00Z"})
    git("checkout", "-q", "-b", "side", cwd=repo)
    (repo / "f.txt").write_text("side\n")
    git("commit", "-qam", "side", cwd=repo, env={"GIT_COMMITTER_DATE": "2020-02-01T00:00:00Z", "GIT_AUTHOR_DATE": "2020-02-01T00:00:00Z"})
    git("checkout", "-q", "main", cwd=repo)
    (repo / "f.txt").write_text("main\n")
    git("commit", "-qam", "main", cwd=repo, env={"GIT_COMMITTER_DATE": "2020-03-01T00:00:00Z", "GIT_AUTHOR_DATE": "2020-03-01T00:00:00Z"})
    git("merge", "-q", "--no-commit", "side", cwd=repo, check=False)
    (repo / "f.txt").write_text("resolved differently\n")
    git("add", "-A", cwd=repo)
    git("commit", "-q", "-m", "merge", cwd=repo, env={"GIT_COMMITTER_DATE": "2020-04-01T00:00:00Z", "GIT_AUTHOR_DATE": "2020-04-01T00:00:00Z"})
    head = git("rev-parse", "HEAD", cwd=repo)

    def last_modified(flag: tuple[str, ...]) -> int:
        out = subprocess.run(["git", "-C", str(repo), *log_args(head, "%at", flag)], capture_output=True, check=True).stdout
        return fold_dates(iter_log_paths([out]), ["f.txt"])["f.txt"][1] // 1000

    with_flag, without = last_modified(("--diff-merges=c",)), last_modified(())
    assert with_flag == 1585699200  # the merge itself (2020-04-01)
    assert without == 1583020800  # the last commit that changed it outside a merge (2020-03-01)


@pytest.mark.parametrize("host", [GitHubHost(lambda: "https://github.com"), FakeHost()], ids=["github", "other"])
async def test_the_history_walk_asks_git_with_the_hosts_date_and_merge_flag(host: Any, tmp_path: Path) -> None:  # noqa: ANN401
    """The wiring: ``CommitHistory._walk`` builds its ``git log`` from the host the sync was given."""
    from types import SimpleNamespace

    from app.connectors.sources.github_teams.git_history import CommitHistory

    seen: list[list[str]] = []

    class Reads:
        def stream(self, _history: Path, args: list[str], _parse: Any, on_spawn: Any = None) -> list[bytes]:  # noqa: ANN401
            seen.append(args)
            return []

        def kill(self) -> None:
            return None

    class Owners:
        async def release(self, _path: Path) -> None:
            return None

    git_obj = SimpleNamespace(host=host, git_bin="git", cache_root=tmp_path, ledger=SimpleNamespace(attach=lambda *_a: None))
    walker = CommitHistory(git_obj)  # type: ignore[arg-type]
    walker._reads = Reads()  # type: ignore[assignment]
    history = tmp_path / "history.git"
    history.mkdir()
    await walker._walk(history, "a" * 40, [], SimpleNamespace(on_spawn=lambda *_a: None, owners=Owners()), "t")  # type: ignore[arg-type]
    assert f"--format=%x01{host.date_format}" in seen[0]
    assert all(flag in seen[0] for flag in host.merge_flag)
    assert ("--diff-merges=c" in seen[0]) == ("--diff-merges=c" in host.merge_flag)


# -- a 401 renews the token once and retries; a 403 never renews --------------------------------------------------------
F401, F403, F404 = git_cli.GitFailure("auth", "401"), git_cli.GitFailure("auth", "403"), git_cli.GitFailure("not_found")


def _attempts(*failures: git_cli.GitFailure | None) -> tuple[list[str | None], Callable[[str | None], Awaitable[tuple[str, git_cli.GitFailure | None]]]]:
    seen: list[str | None] = []
    queue = list(failures)

    async def attempt(token: str | None) -> tuple[str, git_cli.GitFailure | None]:
        seen.append(token)
        failure = queue.pop(0)
        return ("ran", failure)

    return seen, attempt


async def test_401_refresh_once() -> None:
    # 401, renewed, success: one renewal, two runs, the second with the new token
    seen, attempt = _attempts(F401, None)
    calls: list[str | None] = []

    class Host(FakeHost):
        async def refresh_token(self, token_at_entry: str | None) -> str | None:
            calls.append(token_at_entry)
            return "fresh"

    _res, failure, renewed = await RefreshOnce(Host()).run("old", attempt)
    assert failure is None and renewed and seen == ["old", "fresh"] and calls == ["old"]
    # 401 again after the renewal: counted, no third run
    seen, attempt = _attempts(F401, F401)
    calls.clear()
    _res, failure, renewed = await RefreshOnce(Host()).run("old", attempt)
    assert failure == F401 and renewed and seen == ["old", "fresh"] and calls == ["old"]
    # 403 and 404 never renew
    for refused in (F403, F404):
        seen, attempt = _attempts(refused)
        calls.clear()
        _res, failure, renewed = await RefreshOnce(Host()).run("old", attempt)
        assert failure == refused and not renewed and seen == ["old"] and calls == []
    # a token that cannot be renewed (PAT), or a renewal that returns the same token: no retry
    for host in (FakeHost(renewed_to=None), FakeHost(renewed_to="old")):
        seen, attempt = _attempts(F401)
        _res, failure, _renewed = await RefreshOnce(host).run("old", attempt)
        assert failure == F401 and seen == ["old"]
    # a renewal that raises is a counted 401
    class Broken(FakeHost):
        async def refresh_token(self, token_at_entry: str | None) -> str | None:
            raise RuntimeError("endpoint down")

    seen, attempt = _attempts(F401)
    _res, failure, _renewed = await RefreshOnce(Broken()).run("old", attempt)
    assert failure == F401 and seen == ["old"]


class _Stop:
    def reason(self) -> None:
        return None


async def test_401_refresh_once_in_the_listing_runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same rule inside ``GitFetchRunner``: the retry runs with the token the renewal returned, the renewal gets the token
    the refused process was spawned with, and a 403 renews nothing."""
    ran: list[str | None] = []
    renewals: list[str | None] = []
    outcomes = [FetchResult(0, F401), FetchResult(0)]

    async def once(self: GitFetchRunner, repo: Path, sha: str, stop: StopSignal, token: str | None) -> FetchResult:
        ran.append(token)
        return outcomes.pop(0)

    async def renew(entry: str | None) -> str | None:
        renewals.append(entry)
        return "fresh"

    monkeypatch.setattr(GitFetchRunner, "_once", once)
    runner = GitFetchRunner("git", "https://x/y.git", lambda: "old", tmp_path, refresh_token=renew)
    assert (await runner(tmp_path, "a" * 40, stop=_Stop())).failure is None
    assert ran == ["old", "fresh"] and renewals == ["old"]
    ran.clear()
    renewals.clear()
    outcomes[:] = [FetchResult(0, F401), FetchResult(0, F401)]
    assert (await runner(tmp_path, "a" * 40, stop=_Stop())).failure == F401
    assert ran == ["old", "fresh"] and renewals == ["old"], "a second 401 is counted, not retried again"
    ran.clear()
    renewals.clear()
    outcomes[:] = [FetchResult(0, F403)]
    assert (await runner(tmp_path, "a" * 40, stop=_Stop())).failure == F403
    assert ran == ["old"] and renewals == []


async def test_401_refresh_once_in_the_chunk_fetch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``ContentCache.fetch_chunk``: a 401 renews once and the chunk is fetched again with the new token."""
    tokens: list[str | None] = []
    renewals: list[str | None] = []

    async def remote_for(_key: RepoKey) -> GitRemote:
        return GitRemote("https://x/y.git", "old", "oauth2")

    async def renew(entry: str | None) -> str | None:
        renewals.append(entry)
        return "fresh"

    cache = ContentCache(tmp_path / "cache", remote_for, refresh_token=renew)

    async def once(self: ContentCache, key: RepoKey, remote: GitRemote, wanted: Any, *_a: Any, **_k: Any) -> Any:  # noqa: ANN401
        tokens.append(remote.token)
        from app.connectors.core.base.content_cache.content_fetch import _Once

        return _Once(ChunkResult(0, (), 0, F401 if remote.token == "old" else None))

    monkeypatch.setattr(ContentCache, "_fetch_once", once)
    result = await cache.fetch_chunk(
        KEY, ChunkPlan(0, ("a" * 40,), 10), stop=_Stop(), budget=Budget(10**9, 10**9, 10**9, 10**6)  # type: ignore[arg-type]
    )
    assert result.failure is None and tokens == ["old", "fresh"] and renewals == ["old"]
    await cache.close()
