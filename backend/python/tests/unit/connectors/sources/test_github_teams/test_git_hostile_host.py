"""A hostile git host or repository against the listing and content fetches (TG-9, TG-10, TG-35, TG-39, TG-50).

Each test starts real TLS git hosts (``tests/support/git_host.py``) and checks what the host saw and what git left on
disk. The protocol and lazy-fetch layers are checked by behaviour (a request that must not happen), not by reading the
configuration. Promoted from the round-1 QA probes (S8a-QA1..QA6, QA11)."""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
import ssl
import struct
import subprocess
import time
import zlib
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from aiohttp import web

from app.connectors.core.base.content_cache import git_spawn
from app.connectors.core.base.content_cache.content_fetch import ContentCache, GitRemote
from app.connectors.core.base.content_cache.size_budget import ChunkPlan
from app.connectors.core.base.content_cache.types import Budget, RepoKey, StopReason
from app.connectors.sources.github_teams.git_source import (
    GitFetchRunner,
    ListingError,
    ListingRepo,
)
from harness_core.repos import git_cli
from tests.support.git_host import (
    GitHttpHost,
    bare_repository,
    git,
    https_pki,
    working_copy,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

# a subprocess transport that outlives its loop is a failure here, not a warning (R4-4 / R5-4)
pytestmark = [pytest.mark.filterwarnings("error::pytest.PytestUnraisableExceptionWarning")]

KEY = RepoKey("org1", "conn1", "repo1")
BUDGET = Budget(10 * 1024**3, 8 * 1024**3, 0, 10**6)
TOKEN = "ghp_QaProbeNotARealToken987654321"


async def run_async(argv: list[str], env: dict[str, str]) -> int:
    """A command run beside the in-process git host: a blocking ``subprocess.run`` would stop the host's own loop."""
    proc = await asyncio.create_subprocess_exec(
        *argv, env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    return await asyncio.wait_for(proc.wait(), 60)


class Never:
    def reason(self) -> StopReason | None:
        return None


def blob_sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


@pytest.fixture
async def two_hosts(tmp_path: Path) -> AsyncIterator[tuple[GitHttpHost, GitHttpHost, str, str, str]]:
    seed = working_copy(tmp_path / "seed")
    (seed / "a.txt").write_bytes(b"alpha\n")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "a", cwd=seed)
    bare = bare_repository(tmp_path / "srv", "acme/widgets", seed)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare)
    git("config", "uploadpack.allowFilter", "true", cwd=bare)
    big = working_copy(tmp_path / "bigseed")
    (big / "big.bin").write_bytes(os.urandom(8 * 1024 * 1024))
    git("add", "-A", cwd=big)
    git("commit", "-q", "-m", "big", cwd=big)
    nofilter = bare_repository(tmp_path / "srv", "acme/nofilter", big)
    git("config", "uploadpack.allowFilter", "false", cwd=nofilter)
    ca, cert, key = https_pki(["localhost"])
    for name, text in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp_path / f"{name}.pem").write_text(text)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    a = GitHttpHost(tmp_path / "srv")
    b = GitHttpHost(tmp_path / "srv")
    await a.start("127.0.0.1", tls=tls)
    await b.start("127.0.0.1", tls=tls)
    head = git("rev-parse", "HEAD", cwd=seed).strip()
    yield a, b, str(tmp_path / "ca.pem"), head, blob_sha(b"alpha\n")
    await a.stop()
    await b.stop()


def _cache(tmp: Path, url: str, ca: str) -> ContentCache:
    async def remote(_key: RepoKey) -> GitRemote:
        return GitRemote(url, TOKEN)

    return ContentCache(tmp / "cache", remote, ca_file=ca, tick_s=0.05)


def _plan(sha: str) -> ChunkPlan:
    return ChunkPlan(0, (sha,), 6, 0, False, 0, ((sha, 6),))


async def test_redirect_is_refused_and_the_redirect_host_never_sees_the_token(two_hosts, tmp_path: Path) -> None:
    """TG-10 (R1-14): a 302 from the git host to another host."""
    a, b, ca, _head, sha = two_hosts
    a.redirects["/acme/"] = f"https://localhost:{b.port}/acme/widgets.git/info/refs?service=git-upload-pack"
    cache = _cache(tmp_path, f"https://localhost:{a.port}/acme/widgets.git", ca)
    result = await cache.fetch_chunk(KEY, _plan(sha), stop=Never(), budget=BUDGET)
    assert result.failure is not None
    assert result.failure.kind == "redirect", result.failure
    assert b.paths == [], "git followed the redirect"
    assert all(h is None for h in b.authorizations)
    await cache.close()


async def test_listing_fetch_redirect_refused(two_hosts, tmp_path: Path) -> None:
    a, b, ca, head, _sha = two_hosts
    a.redirects["/acme/"] = f"https://localhost:{b.port}/acme/widgets.git/info/refs?service=git-upload-pack"
    url = f"https://localhost:{a.port}/acme/widgets.git"
    runner = GitFetchRunner("/usr/bin/git", url, lambda: TOKEN, tmp_path / "home", ca_file=ca)
    (tmp_path / "home").mkdir()
    repo = ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home")
    with pytest.raises(ListingError) as err:
        await repo.refresh(KEY, head, stop=Never())
    assert err.value.failure.kind == "redirect"
    assert b.paths == []


@pytest.mark.parametrize("scheme", ["http", "file", "ext"])
async def test_non_https_remote_is_refused_before_any_request(two_hosts, tmp_path: Path, scheme: str) -> None:
    """Protocol downgrade / local transports: the fetch config allows https only."""
    a, _b, ca, _head, sha = two_hosts
    marker = tmp_path / "ext-ran"
    url = {
        "http": f"http://127.0.0.1:{a.port}/acme/widgets.git",
        "file": f"file://{tmp_path / 'srv' / 'acme' / 'widgets.git'}",
        "ext": f"ext::sh -c touch% {marker}",
    }[scheme]
    before = len(a.paths)
    cache = _cache(tmp_path, url, ca)
    result = await cache.fetch_chunk(KEY, _plan(sha), stop=Never(), budget=BUDGET)
    assert result.failure is not None
    assert len(a.paths) == before
    assert not marker.exists()
    assert not result.sizes
    await cache.close()


async def test_token_is_in_no_file_of_the_cache_and_no_owner_file(two_hosts, tmp_path: Path) -> None:
    a, _b, ca, _head, sha = two_hosts
    cache = _cache(tmp_path, f"https://localhost:{a.port}/acme/widgets.git", ca)
    result = await cache.fetch_chunk(KEY, _plan(sha), stop=Never(), budget=BUDGET)
    assert result.failure is None, result.failure
    assert any(h and h.startswith("Basic ") for h in a.authorizations)
    needles = [TOKEN.encode(), base64.b64encode(f"x-access-token:{TOKEN}".encode())]
    for base, _dirs, files in os.walk(tmp_path / "cache"):
        for name in files:
            data = Path(base, name).read_bytes()
            assert not any(n in data for n in needles), Path(base, name)
    await cache.close()


async def test_reads_in_a_real_promisor_listing_repo_make_no_request(two_hosts, tmp_path: Path) -> None:
    """TG-50 / lazy fetch: a blob read in the blob:none listing repo with the production read env and config."""
    a, _b, ca, head, sha = two_hosts
    url = f"https://localhost:{a.port}/acme/widgets.git"
    (tmp_path / "home").mkdir()
    runner = GitFetchRunner("/usr/bin/git", url, lambda: TOKEN, tmp_path / "home", ca_file=ca)
    repo = ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home")
    listing = await repo.refresh(KEY, head, stop=Never())
    cfg = (listing.version_dir / "config").read_text()
    assert not git_cli.config_names_a_remote(listing.version_dir), cfg
    before = len(a.paths)
    for env_mut in ({}, {"GIT_NO_LAZY_FETCH": None}):
        env = git_cli.git_env(tmp_path / "home", reads=True)
        for k, v in env_mut.items():
            env.pop(k, None) if v is None else env.__setitem__(k, v)
        done = subprocess.run(
            ["git", *git_spawn.read_config(listing.version_dir), f"--git-dir={listing.version_dir}", "cat-file", "-p", sha],
            env=env, capture_output=True, check=False, timeout=60,
        )
        assert done.returncode != 0
    assert len(a.paths) == before, "a read in the listing repo reached the host"


async def test_hostile_tree_with_dotgit_entry_fails_the_listing_closed(tmp_path: Path) -> None:
    """A tree entry named `.git` (fsck hasDotgit): the listing fetch must refuse it (fsck), not list it."""
    srv = tmp_path / "srv" / "acme" / "evil.git"
    srv.parent.mkdir(parents=True)
    git("init", "-q", "--bare", str(srv))
    blob = subprocess.run(["git", f"--git-dir={srv}", "hash-object", "-w", "--stdin"], input=b"[core]\n\tfsmonitor = touch /tmp/x\n", capture_output=True, check=True).stdout.decode().strip()
    inner = subprocess.run(["git", f"--git-dir={srv}", "mktree"], input=f"100644 blob {blob}\tconfig\n".encode(), capture_output=True, check=True).stdout.decode().strip()
    top = subprocess.run(["git", f"--git-dir={srv}", "mktree", "--missing"], input=f"040000 tree {inner}\t.git\n".encode(), capture_output=True, check=True).stdout.decode().strip()
    env = dict(os.environ, GIT_AUTHOR_NAME="e", GIT_AUTHOR_EMAIL="e@e", GIT_COMMITTER_NAME="e", GIT_COMMITTER_EMAIL="e@e")
    head = subprocess.run(["git", f"--git-dir={srv}", "commit-tree", top, "-m", "x"], capture_output=True, check=True, env=env).stdout.decode().strip()
    git("update-ref", "refs/heads/main", head, cwd=srv)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=srv)
    ca, cert, key = https_pki(["localhost"])
    for name, text in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp_path / f"{name}.pem").write_text(text)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    host = GitHttpHost(tmp_path / "srv")
    await host.start("127.0.0.1", tls=tls)
    try:
        (tmp_path / "home").mkdir()
        runner = GitFetchRunner("/usr/bin/git", f"https://localhost:{host.port}/acme/evil.git", lambda: None, tmp_path / "home", ca_file=str(tmp_path / "ca.pem"))
        repo = ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home")
        with pytest.raises(ListingError) as err:
            await repo.refresh(KEY, head, stop=Never())
        assert err.value.failure.kind == "fsck", err.value.failure
    finally:
        await host.stop()


async def test_a_host_that_ignores_the_blob_filter_does_not_fill_the_listing_with_blobs(two_hosts, tmp_path: Path) -> None:
    """A host without filter support answers the tree-only listing fetch with every blob (git only warns). The listing
    refuses that (the class is ``filter_ignored``, the caller falls back to the API) and nothing is published."""
    a, _b, ca, _head, _sha = two_hosts
    head = git("rev-parse", "HEAD", cwd=tmp_path / "bigseed").strip()
    (tmp_path / "home").mkdir()
    runner = GitFetchRunner("/usr/bin/git", f"https://localhost:{a.port}/acme/nofilter.git", lambda: None, tmp_path / "home", ca_file=ca)
    repo = ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home")
    with pytest.raises(ListingError) as err:
        await repo.refresh(KEY, head, stop=Never())
    assert err.value.failure.kind == "filter_ignored", err.value.failure
    assert repo.current(KEY) is None, "a listing that holds blobs was published"


async def test_the_listing_fetch_is_held_to_the_disk_budget(two_hosts, tmp_path: Path) -> None:
    """The listing fetch runs under the measured disk budget (``ulimit -f``): a host that sends more than the budget
    allows ends the fetch as a disk breach, it does not fill the volume."""
    a, _b, ca, _head, _sha = two_hosts
    head = git("rev-parse", "HEAD", cwd=tmp_path / "bigseed").strip()
    (tmp_path / "home").mkdir()
    runner = GitFetchRunner(
        "/usr/bin/git", f"https://localhost:{a.port}/acme/nofilter.git", lambda: None, tmp_path / "home", ca_file=ca,
        fsize_bytes=lambda: 1024 * 1024,
    )
    repo = ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home")
    with pytest.raises(ListingError) as err:
        await repo.refresh(KEY, head, stop=Never())
    assert err.value.failure.kind in {"disk", "filter_ignored"}, err.value.failure
    assert repo.current(KEY) is None
    size = sum(f.stat().st_size for f in (tmp_path / "cache").rglob("*") if f.is_file())
    assert size < 4 * 1024 * 1024, f"the cache holds {size} bytes after a refused listing"


async def test_a_stalled_listing_fetch_is_killed_by_the_liveness_rule(tmp_path: Path) -> None:
    """A host that accepts the connection and then says nothing: the fetch ends as ``stalled`` (it would otherwise hold
    the sync and its lease for ever)."""
    async def hold(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.sleep(60)  # says nothing; the connection is closed here when the test ends
        finally:
            writer.close()

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        (tmp_path / "home").mkdir()
        runner = GitFetchRunner(
            "/usr/bin/git", f"https://localhost:{port}/acme/x.git", lambda: None, tmp_path / "home", tick_s=0.05, limits=lambda: (0.5, 5.0),
        )
        repo = ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home")
        with pytest.raises(ListingError) as err:
            await asyncio.wait_for(repo.refresh(KEY, "a" * 40, stop=Never()), 60)
        assert err.value.failure.kind == "stalled", err.value.failure
    finally:
        server.close()
        await asyncio.sleep(0)


async def test_the_protocol_layer_alone_stops_a_read_from_reaching_a_host(two_hosts, tmp_path: Path) -> None:
    """TG-35 second layer: even without ``GIT_NO_LAZY_FETCH`` and with a remote named in the repository's own config,
    a read command with the production read environment makes no request (the allowed protocol list is empty)."""
    a, _b, ca, head, sha = two_hosts
    url = f"https://localhost:{a.port}/acme/widgets.git"
    (tmp_path / "home").mkdir()
    runner = GitFetchRunner("/usr/bin/git", url, lambda: TOKEN, tmp_path / "home", ca_file=ca)
    repo = ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home")
    listing = await repo.refresh(KEY, head, stop=Never())
    work = tmp_path / "misconfigured"
    shutil.copytree(listing.version_dir, work)
    git("config", "remote.origin.url", url, cwd=work)
    git("config", "http.sslCAInfo", ca, cwd=work)
    before = len(a.paths)
    env = git_cli.git_env(tmp_path / "home", reads=True)
    env.pop("GIT_NO_LAZY_FETCH", None)
    code = await run_async(
        ["git", *git_spawn.read_config(work), f"--git-dir={work}", "-c", f"http.sslCAInfo={ca}", "cat-file", "-p", sha], env
    )
    assert code != 0
    assert len(a.paths) == before, "a read reached the host through the lazy fetch"


async def test_no_lazy_fetch_alone_stops_a_fetch_environment_from_reaching_a_host(two_hosts, tmp_path: Path) -> None:
    """TG-35 first layer: the fetch environment allows https, so only ``GIT_NO_LAZY_FETCH`` keeps a missing object in
    a repository that names its remote from being fetched behind our back."""
    a, _b, ca, head, sha = two_hosts
    url = f"https://localhost:{a.port}/acme/widgets.git"
    (tmp_path / "home").mkdir()
    runner = GitFetchRunner("/usr/bin/git", url, lambda: TOKEN, tmp_path / "home", ca_file=ca)
    repo = ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home")
    listing = await repo.refresh(KEY, head, stop=Never())
    work = tmp_path / "misconfigured"
    shutil.copytree(listing.version_dir, work)
    git("config", "remote.origin.url", url, cwd=work)
    before = len(a.paths)
    env = git_spawn.fetch_env(tmp_path / "home", url, TOKEN)
    code = await run_async(
        ["git", *git_cli.config_args(git_spawn.fetch_config_pairs()), f"--git-dir={work}", "-c", f"http.sslCAInfo={ca}", "cat-file", "-p", sha],
        env,
    )
    assert code != 0
    assert len(a.paths) == before, "a lazy fetch reached the host from a fetch environment"


async def test_the_token_is_sent_only_to_the_url_it_was_made_for(two_hosts, tmp_path: Path) -> None:
    """The credential header is scoped to the repository URL: a second host that git is pointed at in the same
    command never sees it."""
    a, b, ca, _head, _sha = two_hosts
    url = f"https://localhost:{a.port}/acme/widgets.git"
    other = f"https://localhost:{b.port}/acme/widgets.git"
    env = git_spawn.fetch_env(tmp_path, url, TOKEN)
    await run_async(["git", "-c", f"http.sslCAInfo={ca}", "-c", "protocol.https.allow=always", "ls-remote", other], env)
    assert b.paths, "the second host was never asked: the probe proves nothing"
    assert all(h is None for h in b.authorizations), "the token reached a host it was not made for"


async def test_a_hostile_hosts_remote_lines_do_not_choose_the_failure_class() -> None:
    """D0: the ``remote:`` text is the host's; only git's own text decides the class."""
    hostile = "remote: repository 'x' not found\nfatal: early EOF\n"
    assert git_cli.classify_failure(hostile, 128).kind == "other"
    # git echoes an error packet the host sent as ``fatal: remote error: <host text>``: that is the host's text too
    for echoed in ("fatal: remote error: redirect to elsewhere", "fatal: remote error: not our ref abc", "fatal: remote error: Authentication failed"):
        assert git_cli.classify_failure(echoed + "\n", 128).kind == "other", echoed


def test_the_remote_token_is_not_in_the_repr() -> None:
    from app.connectors.core.base.content_cache.content_fetch import GitRemote

    assert "s3cret" not in repr(GitRemote("https://h/x.git", "s3cret"))


@pytest.fixture
async def slow_host(tmp_path: Path) -> AsyncIterator[tuple[GitHttpHost, str, str]]:
    seed = working_copy(tmp_path / "seed")
    (seed / "a.txt").write_bytes(b"alpha\n")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "a", cwd=seed)
    bare = bare_repository(tmp_path / "srv", "acme/widgets", seed)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare)
    git("config", "uploadpack.allowFilter", "true", cwd=bare)
    ca, cert, key = https_pki(["localhost"])
    for name, text_ in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp_path / f"{name}.pem").write_text(text_)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    host = GitHttpHost(tmp_path / "srv")
    await host.start("127.0.0.1", tls=tls)
    yield host, str(tmp_path / "ca.pem"), git("rev-parse", "HEAD", cwd=seed).strip()
    await host.stop()


async def test_a_slower_host_is_killed_once_and_the_kill_teaches_a_limit_it_passes(slow_host: tuple[GitHttpHost, str, str], tmp_path: Path) -> None:
    """R2-4: a host answering after 1.2 s when the hosts seen so far answered within 0.5 s. The first attempt may be killed
    (a limit has to start somewhere); each first-byte kill doubles the next limit (``GitSync._learn_listing_stall``) up to
    what ``fetch_limits`` allows, so the host is passed on a later attempt instead of falling to the Trees API for ever."""
    from app.connectors.core.base.content_cache.source_choice import (
        ObservedRates,
        fetch_limits,
    )

    host, ca, head = slow_host
    rates = ObservedRates()
    for value in (0.23, 0.24, 0.28, 0.42, 0.5):
        rates.observe("connect_s", value)
    factor = {"v": 1.0}

    def limits() -> tuple[float, float]:
        return fetch_limits(rates, units=100, expected_bytes=1e4, key="listing_bps", factor=factor["v"])

    assert limits()[0] < 1.2, "the premise: the learned limit is below this host's answer time"
    host.delay_s = 1.2
    (tmp_path / "home").mkdir()
    runner = GitFetchRunner("/usr/bin/git", f"https://localhost:{host.port}/acme/widgets.git", lambda: None, tmp_path / "home", ca_file=ca, limits=limits)
    for _attempt in range(4):
        try:
            await repo_refresh(runner, tmp_path, head)
            break
        except ListingError as err:
            assert err.failure.kind == "stalled" and err.failure.detail == "first_byte", err.failure
            factor["v"] *= 2
    else:
        pytest.fail("the host was killed four times: a kill did not raise the limit")


async def repo_refresh(runner: GitFetchRunner, tmp_path: Path, head: str) -> None:
    repo = ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home")
    await repo.refresh(KEY, head, stop=Never())
    assert repo.current(KEY) is not None


class ChattyHost(GitHttpHost):
    """A hostile host that answers a fetch with a ``packfile`` section and then, for ever, one of four things that make a fetch
    look alive by what it prints or drips: a percentage that flips, a new progress label every line, 64 KiB of progress text
    per tenth of a second, or a real pack header followed by one byte of an endless deflate stream every tenth of a second."""

    mode = "flip"
    chunks = 2

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        body = await request.read()
        if not (request.method == "POST" and request.path.endswith("git-upload-pack") and b"command=fetch" in body):
            return await super()._handle(request)
        response = web.StreamResponse(status=200, headers={"Content-Type": "application/x-git-upload-pack-result"})
        await response.prepare(request)
        await response.write(b"000dpackfile\n")

        def band(channel: int, data: bytes) -> bytes:
            return b"%04x" % (len(data) + 5) + bytes([channel]) + data

        if self.mode == "drip":
            # a pack of one blob that claims 1 TiB, then a stored deflate block that is dripped for ever
            header = b"PACK\x00\x00\x00\x02\x00\x00\x00\x01" + b"\xb0\xff\xff\xff\xff\xff\x7f" + b"\x78\x01\x00\xff\xff\x00\x00"
            await response.write(band(1, header))
        if self.mode == "quarter":
            # a pack header and ``chunks`` x 60 kB of stored deflate (the bytes on the wire are the bytes git writes), then nothing
            size = 1 << 30
            head = bytearray([(3 << 4) | (size & 0x0F) | 0x80])
            size >>= 4
            while size:
                head.append((size & 0x7F) | (0x80 if size >> 7 else 0))
                size >>= 7
            z = zlib.compressobj(0)
            await response.write(band(1, b"PACK" + struct.pack(">II", 2, 1) + bytes(head)))
            for _ in range(self.chunks):
                await response.write(band(1, z.compress(os.urandom(60000)) + z.flush(zlib.Z_SYNC_FLUSH)))
            while True:  # holds the connection; a progress-band byte each tick makes a closed client raise, as the other modes do
                await response.write(band(2, b"\r"))
                await asyncio.sleep(0.1)
        n = 0
        while True:
            n += 1
            if self.mode == "flip":
                await response.write(band(2, b"Compressing objects: %3d%%\r" % (1 + n % 2)))
            elif self.mode == "label":
                await response.write(band(2, b"Stage %d: 5%%\r" % n))
            elif self.mode == "volume":
                await response.write(band(2, b"Enumerating objects: " + b"x" * 60000 + b"\r"))
            else:
                await response.write(band(1, b"x"))
            await asyncio.sleep(0.1)


@pytest.fixture
async def chatty(tmp_path: Path) -> AsyncIterator[tuple[ChattyHost, str, str]]:
    seed = working_copy(tmp_path / "seed")
    (seed / "a.txt").write_bytes(b"alpha\n")
    git("add", "-A", cwd=seed)
    git("commit", "-q", "-m", "a", cwd=seed)
    bare = bare_repository(tmp_path / "srv", "acme/widgets", seed)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare)
    git("config", "uploadpack.allowFilter", "true", cwd=bare)
    ca, cert, key = https_pki(["localhost"])
    for name, text_ in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp_path / f"{name}.pem").write_text(text_)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    host = ChattyHost(tmp_path / "srv")
    await host.start("127.0.0.1", tls=tls)
    yield host, str(tmp_path / "ca.pem"), git("rev-parse", "HEAD", cwd=seed).strip()
    await host.stop()


@pytest.mark.parametrize("mode", ["flip", "label", "volume", "drip"])
async def test_a_hostile_host_cannot_hold_a_listing_beyond_its_derived_limits(chatty: tuple[ChattyHost, str, str], tmp_path: Path, mode: str) -> None:
    """R4-1: nothing the host prints or drips is a sign of life. With a first-byte wait of 0.5 s and a deadline of 3 s, every
    shape ends the fetch within the deadline: the printing ones at the first-byte limit (no byte of pack arrives), the dripping
    one at the deadline."""
    host, ca, head = chatty
    host.mode = mode
    (tmp_path / "home").mkdir()
    runner = GitFetchRunner("/usr/bin/git", f"https://localhost:{host.port}/acme/widgets.git", lambda: None, tmp_path / "home", ca_file=ca, tick_s=0.05, limits=lambda: (0.5, 3.0))
    repo = ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home")
    time.monotonic()
    with pytest.raises(ListingError) as err:
        await asyncio.wait_for(repo.refresh(KEY, head, stop=Never()), 30)
    assert err.value.failure.kind == "stalled" and err.value.failure.detail in {"first_byte", "deadline"}, err.value.failure
    if mode != "drip":
        assert err.value.failure.detail == "first_byte"


@pytest.mark.parametrize(("delay", "limit", "killed"), [(1.0, 5.0, False), (3.0, 8.0, False), (3.0, 1.0, True)])
async def test_an_honest_host_that_enumerates_for_a_while_is_killed_only_beyond_its_first_byte_limit(
    slow_host: tuple[GitHttpHost, str, str], tmp_path: Path, delay: float, limit: float, killed: bool
) -> None:
    """R4-1 (honest) / R4-2: a server that takes 3 s before its first byte is healthy at a limit derived for that size of work
    and dead at one derived for a small repository; what it prints while it works changes neither."""
    host, ca, head = slow_host
    host.delay_s = delay
    (tmp_path / "home").mkdir()
    runner = GitFetchRunner("/usr/bin/git", f"https://localhost:{host.port}/acme/widgets.git", lambda: None, tmp_path / "home", ca_file=ca, tick_s=0.05, limits=lambda: (limit, 60.0))
    if killed:
        with pytest.raises(ListingError) as err:
            await repo_refresh(runner, tmp_path, head)
        assert err.value.failure.detail == "first_byte"
    else:
        await repo_refresh(runner, tmp_path, head)


async def test_a_stall_limit_shorter_than_the_tick_is_honoured_not_rounded_up_to_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R2-12 (TK1): with a 0.3 s limit and a 1 s tick the runner looks at least four times within the limit."""
    from app.connectors.core.base.content_cache.git_spawn import RunResult
    from app.connectors.sources.github_teams import git_source

    seen: dict[str, float | None] = {}

    async def fake(args: object, **kw: float | None) -> RunResult:
        seen.update(tick=kw.get("tick_s"), first=kw.get("first_byte_s"))
        return RunResult(0, b"", "")

    monkeypatch.setattr(git_source, "run_git", fake)
    runner = GitFetchRunner("/usr/bin/git", "https://localhost:1/x.git", lambda: None, tmp_path, tick_s=1.0, limits=lambda: (0.3, 3.0))
    (tmp_path / "repo").mkdir()
    await runner(tmp_path / "repo", "a" * 40, stop=Never())
    assert seen["first"] == 0.3 and seen["tick"] is not None and seen["tick"] <= 0.3 / 4 + 1e-9, seen


_QUARTER_EXPECTED = 400_000.0  # the host sends about 120 kB: over a quarter (SLACK squared) of this


async def test_a_listing_killed_at_its_deadline_reports_the_kill_with_what_it_received(chatty: tuple[ChattyHost, str, str], tmp_path: Path) -> None:
    """R6-4 (A5): a listing the host holds after a quarter of its bytes is reported to the observer as a kill, with the bytes
    it had and the bytes it was expected to bring: that is what lets the retry be given the time a slow link needs."""
    host, ca, head = chatty
    host.mode = "quarter"
    (tmp_path / "home").mkdir()
    seen: list[git_spawn.FetchObservation] = []
    runner = GitFetchRunner(
        "/usr/bin/git", f"https://localhost:{host.port}/acme/widgets.git", lambda: None, tmp_path / "home", ca_file=ca, tick_s=0.05,
        limits=lambda: (30.0, 3.0, _QUARTER_EXPECTED), observer=seen.append,
    )
    repo = ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home")
    with pytest.raises(ListingError) as err:
        await asyncio.wait_for(repo.refresh(KEY, head, stop=Never()), 60)
    assert err.value.failure.detail == "deadline", err.value.failure
    killed = [o for o in seen if o.killed]
    assert len(killed) == 1 and killed[0].kind == "listing", seen
    assert killed[0].bytes_received * 4 >= _QUARTER_EXPECTED and killed[0].expected_bytes == _QUARTER_EXPECTED
    assert not [o for o in seen if not o.killed], "a killed fetch was also reported as finished"


async def test_a_chunk_killed_at_its_deadline_reports_the_kill_with_what_it_received(chatty: tuple[ChattyHost, str, str], tmp_path: Path) -> None:
    """R6-4 (A6): the same for a content chunk."""
    host, ca, _head = chatty
    host.mode = "quarter"
    seen: list[git_spawn.FetchObservation] = []

    async def remote(_key: RepoKey) -> GitRemote:
        return GitRemote(f"https://localhost:{host.port}/acme/widgets.git", None)

    cache = ContentCache(
        tmp_path / "cache", remote, ca_file=ca, tick_s=0.05, observer=seen.append, liveness=lambda _plan: (30.0, 3.0, _QUARTER_EXPECTED)
    )
    sha = "ab" * 20
    plan = ChunkPlan(0, (sha,), 4_000_000, 0, False, 0, ((sha, 4_000_000),), 0)
    try:
        result = await asyncio.wait_for(cache.fetch_chunk(KEY, plan, stop=Never(), budget=BUDGET), 60)
    finally:
        await cache.close()
    assert result.failure is not None and result.failure.detail == "deadline", result.failure
    killed = [o for o in seen if o.killed]
    assert len(killed) == 1 and killed[0].kind == "chunk", seen
    assert killed[0].bytes_received * 4 >= _QUARTER_EXPECTED and killed[0].expected_bytes == _QUARTER_EXPECTED
