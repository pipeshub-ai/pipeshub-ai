"""The git source against a hostile or faulty host and a hostile repository (S8a TG-10, TG-15, TG-38, TG-39, TG-43).

Everything runs real ``git`` against a local smart-HTTP host over TLS (``tests/support/git_host.GitHttpHost``), through the
production fetch runner and content cache. What the host sends is data: a redirect, an error status, an ignored filter, a
tree entry named ``.git``.
"""

from __future__ import annotations

import hashlib
import logging
import os
import resource
import shutil
import ssl
import subprocess
import time
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache import git_spawn
from app.connectors.core.base.content_cache.content_fetch import ContentCache, GitRemote
from app.connectors.core.base.content_cache.size_budget import ChunkPlan
from app.connectors.core.base.content_cache.types import Budget, RepoKey, StopReason
from app.connectors.sources.github_teams.git_source import (
    GitFetchRunner,
    ListingError,
    ListingRepo,
)
from tests.support.git_host import (
    GitHttpHost,
    bare_repository,
    git,
    https_pki,
    working_copy,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = pytest.mark.skipif(shutil.which("setpriv") is None, reason="setpriv is part of the product image")

KEY = RepoKey("org1", "conn1", "repo1")
BUDGET = Budget(10 * 1024**3, 8 * 1024**3, 0, 10**6)
TOKEN = "ghp_NotARealTokenForHostileHostTests987654321"
GIT_BIN = "/usr/bin/git"
IDENT = {"GIT_AUTHOR_NAME": "e", "GIT_AUTHOR_EMAIL": "e@e", "GIT_COMMITTER_NAME": "e", "GIT_COMMITTER_EMAIL": "e@e"}


class Never:
    def reason(self) -> StopReason | None:
        return None


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


class Hosts:
    def __init__(self, tmp: Path, a: GitHttpHost, b: GitHttpHost, ca: str, head: str, sha: str, tls: ssl.SSLContext) -> None:
        self.tmp, self.a, self.b, self.ca, self.head, self.sha, self.tls = tmp, a, b, ca, head, sha, tls
        self.url = f"https://localhost:{a.port}/acme/widgets.git"

    def cache(self, url: str | None = None) -> ContentCache:
        async def remote(_key: RepoKey) -> GitRemote:
            return GitRemote(url or self.url, TOKEN)

        return ContentCache(self.tmp / "cache", remote, ca_file=self.ca, tick_s=0.05)

    def listing(self, url: str | None = None, **runner: object) -> ListingRepo:
        (self.tmp / "home").mkdir(exist_ok=True)
        fetch = GitFetchRunner(GIT_BIN, url or self.url, lambda: TOKEN, self.tmp / "home", ca_file=self.ca, **runner)  # type: ignore[arg-type]
        return ListingRepo(self.tmp / "cache", fetch, home=self.tmp / "home")

    def plan(self, sha: str | None = None) -> ChunkPlan:
        sha = sha or self.sha
        return ChunkPlan(0, (sha,), 6, 0, False, 0, ((sha, 6),))


def tls_pair(tmp: Path) -> tuple[ssl.SSLContext, str]:
    ca, cert, key = https_pki(["localhost"])
    for name, text in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp / f"{name}.pem").write_text(text)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp / "cert.pem"), str(tmp / "key.pem"))
    return tls, str(tmp / "ca.pem")


@pytest.fixture
async def hosts(tmp_path: Path) -> AsyncIterator[Hosts]:
    seed = working_copy(tmp_path / "seed")
    (seed / "a.txt").write_bytes(b"alpha\n")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "a", cwd=seed)
    bare = bare_repository(tmp_path / "srv", "acme/widgets", seed)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare)
    git("config", "uploadpack.allowFilter", "true", cwd=bare)
    tls, ca = tls_pair(tmp_path)
    a, b = GitHttpHost(tmp_path / "srv"), GitHttpHost(tmp_path / "srv")
    await a.start("127.0.0.1", tls=tls)
    await b.start("127.0.0.1", tls=tls)
    yield Hosts(tmp_path, a, b, ca, git("rev-parse", "HEAD", cwd=seed), blob_sha(b"alpha\n"), tls)
    await a.stop()
    await b.stop()


# -- TG-10: hardening ------------------------------------------------------------------------------------------------------
# (a 302 to another host, a non-https remote, the token at rest and in the listing's own reads are in test_git_hostile_host.py)
def _remote_forms(hosts: Hosts, tmp: Path) -> dict[str, str]:
    path = tmp / "srv" / "acme" / "widgets.git"
    return {
        "http": f"http://127.0.0.1:{hosts.a.port}/acme/widgets.git",
        "file": f"file://{path}",
        "ext": f"ext::sh -c touch% {tmp / 'ext-ran'}",
        "absolute path": str(path),
        "relative path": os.path.relpath(path),
        "bare name": "origin",
        "scp-like": "git@localhost:acme/widgets.git",
    }


@pytest.mark.parametrize("form", ["http", "file", "ext", "absolute path", "relative path", "bare name", "scp-like"])
async def test_only_an_https_remote_is_ever_used_other_forms_are_refused_before_any_request(hosts: Hosts, form: str) -> None:
    """A path or a bare name would be a local fetch, ``ext::`` a command: the fetch config allows https only."""
    url = _remote_forms(hosts, hosts.tmp)[form]
    before = len(hosts.a.paths)
    cache = hosts.cache(url)
    try:
        result = await cache.fetch_chunk(KEY, hosts.plan(), stop=Never(), budget=BUDGET)
    finally:
        await cache.close()
    assert result.failure is not None, f"a {form} remote fetched"
    assert result.fetched == 0 and not result.sizes
    assert len(hosts.a.paths) == before, "a request reached the host"
    assert not (hosts.tmp / "ext-ran").exists()


async def test_the_listing_fetch_refuses_a_local_path_remote_too(hosts: Hosts) -> None:
    path = hosts.tmp / "srv" / "acme" / "widgets.git"
    with pytest.raises(ListingError):
        await hosts.listing(str(path)).refresh(KEY, hosts.head, stop=Never())


async def test_hooks_planted_in_a_repository_of_the_cache_never_run(hosts: Hosts) -> None:
    """A hook the repository carries would run on the first ``update-ref``: the chain turns hooks off."""
    repo = hosts.listing()
    first = await repo.refresh(KEY, hosts.head, stop=Never())
    marker = hosts.tmp / "hook-ran"
    hook = first.version_dir / "hooks" / "reference-transaction"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    control = subprocess.run(
        [GIT_BIN, f"--git-dir={first.version_dir}", "update-ref", "refs/control", hosts.head],
        env={"PATH": "/usr/bin:/bin", "HOME": str(hosts.tmp), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"},
        capture_output=True, check=False,
    )
    assert control.returncode == 0 and marker.exists(), "the control: an unhardened git runs the hook"
    marker.unlink()
    # a new head: the refresh copies the version (hook included), fetches, runs update-ref and rev-parse in the copy
    seed = hosts.tmp / "seed"
    (seed / "b.txt").write_text("b\n")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "b", cwd=seed)
    git("push", "-q", str(hosts.tmp / "srv" / "acme" / "widgets.git"), "main", cwd=seed)
    second = await repo.refresh(KEY, git("rev-parse", "HEAD", cwd=seed), stop=Never())
    assert second.refetched
    assert (second.version_dir / "hooks" / "reference-transaction").exists(), "the copy carried the hook"
    assert not marker.exists(), "a hook of the repository ran"


# -- TG-15: classes from a real git against a faulty host ----------------------------------------------------------------
@pytest.mark.parametrize(
    ("status", "body", "kind", "detail"),
    [
        (401, b"Unauthorized", "auth", None),
        (403, b"Forbidden", "auth", None),
        (404, b"Not Found", "not_found", None),
        (429, b"Too Many Requests", "http_status", "429"),
        (500, b"boom", "http_status", "500"),
        (502, b"Bad Gateway", "http_status", "502"),
    ],
)
async def test_a_refusing_host_is_classified_by_what_git_reports(
    hosts: Hosts, status: int, body: bytes, kind: str, detail: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    hosts.a.faults["/acme/"] = (status, body)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(ListingError) as err:
            await hosts.listing().refresh(KEY, hosts.head, stop=Never())
        cache = hosts.cache()
        try:
            chunk = await cache.fetch_chunk(KEY, hosts.plan(), stop=Never(), budget=BUDGET)
        finally:
            await cache.close()
    assert (err.value.failure.kind, err.value.failure.detail) == (kind, detail)
    assert chunk.failure is not None and (chunk.failure.kind, chunk.failure.detail) == (kind, detail)
    assert not any("remote:" in r.getMessage() or body.decode() in r.getMessage() for r in caplog.records), "host text was logged"


async def test_a_listing_fetch_that_works_logs_none_of_the_hosts_progress_lines(hosts: Hosts, caplog: pytest.LogCaptureFixture) -> None:
    """``remote: Enumerating objects`` and the like are the host's text: parsed for liveness at most, in no log line."""
    with caplog.at_level(logging.DEBUG):
        await hosts.listing().refresh(KEY, hosts.head, stop=Never())
    assert not any("remote:" in r.getMessage() for r in caplog.records)


# -- TG-39 / TG-43 / TG-38: hostile repositories ------------------------------------------------------------------------------
def _raw(srv: Path, kind: str, body: bytes) -> str:
    out = subprocess.run(
        ["git", f"--git-dir={srv}", "hash-object", "-w", "--literally", "-t", kind, "--stdin"],
        input=body, capture_output=True, check=True, env={"PATH": os.environ["PATH"]},
    )
    return out.stdout.decode().strip()


def _tree(entries: list[tuple[str, bytes, str]]) -> bytes:
    return b"".join(mode.encode() + b" " + name + b"\0" + bytes.fromhex(sha) for mode, name, sha in entries)


def _hostile_repo(root: Path, name: str, *, entries: list[tuple[str, bytes, str]] | None = None, timezone: str = "+0000",
                  ) -> tuple[Path, str]:
    """A bare repository whose only commit has a tree of ``entries`` (raw, so it may break fsck) and a given timezone."""
    srv = root / "srv" / "acme" / f"{name}.git"
    srv.parent.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "--bare", str(srv))
    blob = _raw(srv, "blob", b"payload\n")
    top = _raw(srv, "tree", _tree([(m, n, blob if s == "BLOB" else s) for m, n, s in (entries or [("100644", b"ok.txt", "BLOB")])]))
    commit = _raw(srv, "commit", f"tree {top}\nauthor e <e@e> 1700000000 {timezone}\ncommitter e <e@e> 1700000000 {timezone}\n\nx\n".encode())
    git("update-ref", "refs/heads/main", commit, cwd=srv)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=srv)
    git("config", "uploadpack.allowFilter", "true", cwd=srv)
    return srv, commit


@pytest.fixture
async def evil(tmp_path: Path) -> AsyncIterator[tuple[Path, GitHttpHost, str]]:
    tls, ca = tls_pair(tmp_path)
    host = GitHttpHost(tmp_path / "srv")
    await host.start("127.0.0.1", tls=tls)
    yield tmp_path, host, ca
    await host.stop()


async def _list(evil_: tuple[Path, GitHttpHost, str], name: str, head: str) -> list[bytes]:
    tmp, host, ca = evil_
    (tmp / "home").mkdir(exist_ok=True)
    runner = GitFetchRunner(GIT_BIN, f"https://localhost:{host.port}/acme/{name}.git", lambda: None, tmp / "home", ca_file=ca)
    repo = ListingRepo(tmp / "cache", runner, home=tmp / "home")
    listing = await repo.refresh(KEY, head, stop=Never())
    return [e.path for e in repo.list_tree(listing)]


@pytest.mark.parametrize(
    ("label", "entries", "fsck_id"),
    [
        ("dotdot", [("100644", b"..", "BLOB")], "hasDotdot"),
        ("full pathname", [("100644", b"a/b", "BLOB")], "fullPathname"),
    ],
)
async def test_a_repository_with_a_path_that_escapes_is_refused_closed(
    evil: tuple[Path, GitHttpHost, str], label: str, entries: list[tuple[str, bytes, str]], fsck_id: str
) -> None:
    tmp = evil[0]
    inner_srv = tmp / "srv" / "acme" / f"{label.replace(' ', '')}.git"
    inner_srv.parent.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "--bare", str(inner_srv))
    blob = _raw(inner_srv, "blob", b"[core]\n\tfsmonitor = touch /tmp/x\n")
    inner_tree = _raw(inner_srv, "tree", _tree([("100644", b"config", blob)]))
    top = _raw(inner_srv, "tree", _tree([(m, n, inner_tree if s == "TREE" else blob) for m, n, s in entries]))
    commit = _raw(inner_srv, "commit", f"tree {top}\nauthor e <e@e> 1700000000 +0000\ncommitter e <e@e> 1700000000 +0000\n\nx\n".encode())
    git("update-ref", "refs/heads/main", commit, cwd=inner_srv)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=inner_srv)
    git("config", "uploadpack.allowFilter", "true", cwd=inner_srv)
    with pytest.raises(ListingError) as err:
        await _list(evil, label.replace(" ", ""), commit)
    assert err.value.failure.kind == "fsck", (fsck_id, err.value.failure)
    assert err.value.failure.detail == fsck_id


@pytest.mark.xfail(
    strict=True,
    reason="QA-S8a-12: the listing fetch lacks the fsck tolerance list the chunk fetch has (git_source.GitFetchRunner.git_args never adds "
    "git_spawn.fsck_args), so a repository with a badTimezone commit fails the listing although TG-39 says it is accepted",
)
async def test_a_commit_with_a_bad_timezone_is_accepted_by_the_listing(evil: tuple[Path, GitHttpHost, str]) -> None:
    _srv, commit = _hostile_repo(evil[0], "badtz", timezone="+99999")
    assert await _list(evil, "badtz", commit) == [b"ok.txt"]


@pytest.mark.xfail(
    strict=True,
    reason="QA-S8a-12: as above, for a zero-padded file mode in a tree",
)
async def test_a_tree_with_a_zero_padded_filemode_is_accepted_by_the_listing(evil: tuple[Path, GitHttpHost, str]) -> None:
    _srv, commit = _hostile_repo(evil[0], "padded", entries=[("0100644", b"ok.txt", "BLOB")])
    assert await _list(evil, "padded", commit) == [b"ok.txt"]


def test_no_message_is_both_tolerated_and_fatal_and_the_tolerated_ones_are_passed_to_fetch() -> None:
    assert not set(git_spawn.FSCK_TOLERATED) & git_spawn.FSCK_FATAL
    args = git_spawn.fsck_args()
    for message in git_spawn.FSCK_TOLERATED:
        assert f"fetch.fsck.{message}=ignore" in args
    assert not any(f"fetch.fsck.{m}" in " ".join(args) for m in git_spawn.FSCK_FATAL), "a fatal message was switched off"


@pytest.mark.xfail(
    strict=True,
    reason="TG-43 is not built: a SHA-256 repository is refused (fail closed: class 'other') but not with the class object_format",
)
async def test_a_sha256_repository_is_refused_with_the_object_format_class(evil: tuple[Path, GitHttpHost, str]) -> None:
    tmp, host, ca = evil
    srv = tmp / "srv" / "acme" / "sha256.git"
    srv.parent.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "--bare", "--object-format=sha256", str(srv))
    work = tmp / "w256"
    work.mkdir()
    git("init", "-q", "--object-format=sha256", "-b", "main", cwd=work)
    (work / "a.txt").write_text("a\n")
    git("add", "-A", cwd=work)
    git("commit", "-q", "-m", "a", cwd=work)
    git("push", "-q", str(srv), "main", cwd=work)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=srv)
    git("config", "uploadpack.allowFilter", "true", cwd=srv)
    head40 = "1" * 40  # GitHub reports a 40-hex commit id; a SHA-256 host cannot serve it
    with pytest.raises(ListingError) as err:
        await _list(evil, "sha256", head40)
    assert err.value.failure.kind == "object_format", err.value.failure


async def test_a_tree_nested_beyond_any_sane_depth_is_listed_or_refused_in_bounded_time_and_memory(evil: tuple[Path, GitHttpHost, str]) -> None:
    """TG-38: 4,200 levels (git's own default limit is 2,048 from 2.45). Either outcome is acceptable; hanging or
    consuming memory in proportion is not."""
    tmp = evil[0]
    depth = 4200
    srv = tmp / "srv" / "acme" / "deep.git"
    srv.parent.mkdir(parents=True, exist_ok=True)
    git("init", "-q", "--bare", str(srv))
    path = "/".join(["d"] * depth) + "/f"
    stream = f"commit refs/heads/main\ncommitter e <e@e> 1700000000 +0000\ndata 1\nx\nM 100644 inline {path}\ndata 2\nx\n\n"
    subprocess.run(["git", f"--git-dir={srv}", "fast-import", "--quiet"], input=stream.encode(), check=True, env={"PATH": os.environ["PATH"]})
    commit = git("rev-parse", "refs/heads/main", cwd=srv)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=srv)
    git("config", "uploadpack.allowFilter", "true", cwd=srv)
    started, rss_before = time.monotonic(), resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    try:
        paths = await _list(evil, "deep", commit)
        outcome = f"listed {len(paths)}"
    except ListingError as err:
        outcome = f"refused {err.failure.kind}"
    elapsed = time.monotonic() - started
    assert elapsed < 60, f"{outcome} after {elapsed:.0f}s"
    assert resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss - rss_before < 1024 * 1024, "git used over 1 GiB (ru_maxrss is in KiB)"
    assert outcome.startswith(("listed", "refused"))
