"""Content is the blob, never the checkout (S8a TG-3), and a read that does not hash to its sha is a miss (TG-20 re-hash).

A repository whose ``.gitattributes`` would change bytes in a checkout or an archive (line endings, ``$Id$``, ``export-subst``,
a working-tree encoding, an LFS pointer) is fetched through the content cache and read back: every file is the blob's bytes.
Each trap is shown to bite first: the same repository checked out gives different bytes.
"""

from __future__ import annotations

import hashlib
import io
import os
import ssl
import subprocess
import tarfile
import zlib
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache.content_fetch import ContentCache, GitRemote
from app.connectors.core.base.content_cache.size_budget import ChunkPlan
from app.connectors.core.base.content_cache.types import Budget, RepoKey, StopReason
from tests.support.git_host import (
    GitHttpHost,
    bare_repository,
    git,
    https_pki,
    working_copy,
)
from tests.support.setpriv import needs_setpriv

if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from pathlib import Path

pytestmark = needs_setpriv

KEY = RepoKey("org1", "conn1", "repo1")
BUDGET = Budget(10 * 1024**3, 8 * 1024**3, 0, 10**6)

ATTRIBUTES = b"""\
crlf.html text eol=crlf
ident.txt ident
subst.txt export-subst
ignored.txt export-ignore
utf16.txt text working-tree-encoding=UTF-16LE
lfs.bin filter=lfs diff=lfs merge=lfs -text
"""

# name -> the bytes the blob holds. ``crlf.html`` is stored with LF and checked out with CRLF; ``utf16.txt`` is stored as UTF-8.
FILES: dict[str, bytes] = {
    "crlf.html": b"<html>\n<body>\n</body>\n</html>\n",
    "ident.txt": b"$Id$\nbody\n",
    "subst.txt": b"$Format:%H$\n",
    "ignored.txt": b"only in the repository\n",
    "utf16.txt": "héllo wörld\n".encode(),
    "lfs.bin": b"version https://git-lfs.github.com/spec/v1\noid sha256:" + b"0" * 64 + b"\nsize 123456789\n",
    "empty.txt": b"",
    "latin1.txt": b"caf\xe9 \xff\xfe not utf-8\n",
    "nul.bin": b"a\x00b\x00\r\n\r",
}
CHECKOUT_DIFFERS = ("crlf.html", "ident.txt", "utf16.txt")


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


class Never:
    def reason(self) -> StopReason | None:
        return None


class Served:
    def __init__(self, tmp: Path, host: GitHttpHost, ca: str, bare: Path, shas: dict[str, str]) -> None:
        self.tmp, self.host, self.ca, self.bare, self.shas = tmp, host, ca, bare, shas
        self.url = f"https://localhost:{host.port}/acme/widgets.git"

    def cache(self) -> ContentCache:
        async def remote(_key: RepoKey) -> GitRemote:
            return GitRemote(self.url, "ghp_NotARealToken0123456789")

        return ContentCache(self.tmp / "cache", remote, ca_file=self.ca, tick_s=0.05)

    def plan(self, names: list[str]) -> ChunkPlan:
        sizes = tuple((self.shas[n], len(FILES[n])) for n in names)
        return ChunkPlan(0, tuple(self.shas[n] for n in names), sum(v for _, v in sizes), 0, False, 0, sizes)


@pytest.fixture
async def served(tmp_path: Path) -> AsyncIterator[Served]:
    seed = working_copy(tmp_path / "seed")
    for name, data in FILES.items():
        (seed / name).write_bytes(data)
    os.symlink("crlf.html", seed / "link")
    git("add", "-A", cwd=seed)  # before the attributes exist: the blobs hold exactly FILES
    (seed / ".gitattributes").write_bytes(ATTRIBUTES)
    git("add", ".gitattributes", cwd=seed)
    git("commit", "-q", "-m", "all", cwd=seed)
    bare = bare_repository(tmp_path / "srv", "acme/widgets", seed)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare)
    ca, cert, key = https_pki(["localhost"])
    for name, text in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp_path / f"{name}.pem").write_text(text)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    host = GitHttpHost(tmp_path / "srv")
    await host.start("127.0.0.1", tls=tls)
    shas = {name: blob_sha(data) for name, data in FILES.items()}
    shas["link"] = blob_sha(b"crlf.html")
    yield Served(tmp_path, host, str(tmp_path / "ca.pem"), bare, shas)
    await host.stop()


def isolated_git_env(**extra: str) -> dict[str, str]:
    """The environment of a git command that is a test's own reading of a repository: no system or global configuration. A CI
    image's system config can name the ``lfs`` filter as required, and ``git archive`` then runs its smudge on ``lfs.bin`` (a
    pointer with a made-up oid) and dies with 128: the host's filters are not what these tests are about."""
    return {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, **extra}


def test_the_archive_control_does_not_depend_on_the_hosts_git_configuration(tmp_path: Path, served: Served) -> None:
    """The failure seen on CI (exit 128 from ``git archive``): a system config that requires the lfs filter. Simulated with a
    system config file; the plain environment fails, the isolated one does not."""
    system = tmp_path / "gitconfig-system"
    system.write_text('[filter "lfs"]\n\tsmudge = git-lfs-not-installed smudge %f\n\trequired = true\n')
    commit = subprocess.run(
        ["git", f"--git-dir={served.bare}", "for-each-ref", "--count=1", "--format=%(objectname)", "refs/heads"],
        capture_output=True, check=True, env=isolated_git_env(), text=True,
    ).stdout.strip()
    archive = ["git", f"--git-dir={served.bare}", "archive", "--format=tar", commit]
    plain = {"PATH": os.environ["PATH"], "GIT_CONFIG_SYSTEM": str(system)}
    assert subprocess.run(archive, env=plain, capture_output=True, check=False).returncode == 128, "the premise: a host config can break it"
    assert subprocess.run(archive, env=isolated_git_env(GIT_CONFIG_SYSTEM=str(system)), capture_output=True, check=False).returncode == 0


def test_the_traps_bite_a_checkout_of_the_same_repository_gives_other_bytes(tmp_path: Path, served: Served) -> None:
    """The control: without it the next test could pass on a repository whose attributes change nothing."""
    out = tmp_path / "checkout"
    git("-c", "protocol.file.allow=always", "clone", "-q", str(served.bare), str(out), cwd=tmp_path)
    for name in CHECKOUT_DIFFERS:
        assert (out / name).read_bytes() != FILES[name], f"{name}: the checkout equals the blob, the trap does not bite"
    assert (out / "crlf.html").read_bytes().count(b"\r\n") == 4
    assert (out / "ident.txt").read_bytes().startswith(b"$Id: ")
    assert (out / "utf16.txt").read_bytes() == FILES["utf16.txt"].decode().encode("utf-16-le")
    env = isolated_git_env()
    # the commit by branch, not "HEAD": on a host whose default branch is not the one the repository was pushed to, HEAD names nothing
    commit = subprocess.run(
        ["git", f"--git-dir={served.bare}", "for-each-ref", "--count=1", "--format=%(objectname)", "refs/heads"],
        capture_output=True, check=True, env=env, text=True,
    ).stdout.strip()
    done = subprocess.run(
        ["git", f"--git-dir={served.bare}", "archive", "--format=tar", commit], capture_output=True, check=False, env=env,
    )
    assert done.returncode == 0, f"git archive exited {done.returncode}: {done.stderr.decode(errors='replace')}"  # the cause, in the log
    archive = done.stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        assert "ignored.txt" not in tar.getnames(), "export-ignore acts on archives"
        member = tar.extractfile("subst.txt")
        assert member is not None and member.read() != FILES["subst.txt"], "export-subst acts on archives"


async def test_blob_bytes_not_checkout_bytes(served: Served) -> None:
    cache = served.cache()
    try:
        got = await cache.fetch_chunk(KEY, served.plan(list(FILES)), stop=Never(), budget=BUDGET)
        assert got.failure is None and got.missing == () and got.fetched == len(FILES), got
        for name in FILES:
            assert await cache.read_blob(KEY, served.shas[name]) == FILES[name], f"{name}: served bytes are not the blob's"
        # a symlink's blob is its target path, read as bytes, never followed
        link = ChunkPlan(1, (served.shas["link"],), 9, 0, False, 0, ((served.shas["link"], 9),))
        got = await cache.fetch_chunk(KEY, link, stop=Never(), budget=BUDGET)
        assert got.failure is None and got.fetched == 1, got
        assert await cache.read_blob(KEY, served.shas["link"]) == b"crlf.html"
        assert (b"" == await cache.read_blob(KEY, served.shas["empty.txt"])), "an empty blob is b'', not a miss"
    finally:
        await cache.close()


async def test_bytes_that_do_not_hash_to_their_sha_are_a_miss_never_served(served: Served) -> None:
    """TG-20: git's own reader serves an object stored under a name its content does not hash to; the cache must not."""
    cache = served.cache()
    try:
        await cache.fetch_chunk(KEY, served.plan(["crlf.html"]), stop=Never(), budget=BUDGET)
        forged = "ab" * 20
        loose = cache.content_dir(KEY) / "objects" / forged[:2]
        loose.mkdir(parents=True, exist_ok=True)
        (loose / forged[2:]).write_bytes(zlib.compress(b"blob 5\0hello"))
        raw = subprocess.run(
            ["git", f"--git-dir={cache.content_dir(KEY)}", "cat-file", "blob", forged],
            capture_output=True, check=False, env=isolated_git_env(),
        )
        assert raw.stdout == b"hello", "the control: git itself serves the forged object"
        assert await cache.read_blob(KEY, forged) is None, "the cache served bytes that do not hash to the requested sha"
        assert await cache.read_blob(KEY, served.shas["crlf.html"]) == FILES["crlf.html"], "and the server still works"
    finally:
        await cache.close()


async def test_the_same_chunk_fetched_for_two_records_keeps_both_ids_in_the_pack_manifest(served: Served) -> None:
    """Review thread, at its call site: the same wants fetched again (same objects, same pack) for a second record must leave both
    ids in the manifest: the pack is not unused while the first record has not finished."""
    cache = served.cache()
    try:
        sha = served.shas["crlf.html"]
        plan = served.plan(["crlf.html"])
        first = await cache.fetch_chunk(KEY, plan, stop=Never(), budget=BUDGET, members={sha: ["rec-old"]})
        second = await cache.fetch_chunk(KEY, plan, stop=Never(), budget=BUDGET, members={sha: ["rec-new"]})
        assert first.failure is None and second.failure is None
        assert set(first.packs) & set(second.packs), "the premise: the second fetch produced the same pack"
        ids = {r for pack in cache.pack_members(KEY) for r in pack.record_ids}
        assert ids == {"rec-old", "rec-new"}, ids
    finally:
        await cache.close()
