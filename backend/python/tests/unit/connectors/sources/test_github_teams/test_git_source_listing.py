"""The listing half of the git source: versioned listing dirs, streamed ls-tree into the RepoIndex, name encoding."""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from typing import TYPE_CHECKING, Never

import pytest

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.repo_index import RepoIndex
from app.connectors.core.base.content_cache.types import Decision, RepoKey
from app.connectors.sources.github_teams import git_source as gs
from app.connectors.sources.github_teams.git_source import (
    SYNCED_REF,
    FetchResult,
    GitFetchRunner,
    ListingCounts,
    ListingError,
    ListingRepo,
    ListingResult,
    api_kept_entries,
    index_listing,
)
from harness_core.repos import git_cli

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

KEY = RepoKey("org1", "con1", "42")
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}


def git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], env=ENV, input=stdin, capture_output=True, check=True)
    return out.stdout.decode().strip()


class Stop:
    def reason(self) -> None:
        return None


class LocalRunner:
    """Fetches from a local source repository over file://, shaped like the production fetch."""

    def __init__(self, source: Path) -> None:
        self.source, self.calls, self.fail_at = source, [], None

    async def __call__(self, repo: Path, sha: str, *, stop) -> FetchResult:
        self.calls.append(sha)
        if self.fail_at == "before":
            return FetchResult(0, git_cli.GitFailure("http_status", "502"))
        subprocess.run(["git", "--git-dir", str(repo), "-c", "protocol.file.allow=always", "fetch", "--depth=1",
                        "--filter=blob:none", "--no-tags", "--no-write-fetch-head", "-q", f"file://{self.source}", sha],
                       env=ENV, check=True, capture_output=True)
        return FetchResult(1234)


def make_source(tmp_path: Path, files: dict[bytes, bytes], name: str = "src") -> tuple[Path, str]:
    src = tmp_path / name
    src.mkdir()
    git(src, "init", "-q")
    git(src, "config", "uploadpack.allowFilter", "true")
    git(src, "config", "uploadpack.allowAnySHA1InWant", "true")
    for path, data in files.items():
        full = os.path.join(bytes(src), path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(data)
    os.symlink("a.txt", src / "link")
    git(src, "add", "-A")
    git(src, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},sub")
    git(src, "commit", "-q", "-m", "c")
    return src, git(src, "rev-parse", "HEAD")


def listing_repo(tmp_path: Path, runner) -> ListingRepo:
    return ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home")


FILES = {b"a.txt": b"a", b"d/e.txt": b"e", b"d/f/g.txt": b"g", b"bad\xff.txt": b"b", b"p%41/x": b"x", b"file%20name.txt": b"n"}


@pytest.fixture
def source(tmp_path: Path) -> tuple[Path, str]:
    return make_source(tmp_path, FILES)


def run(coro) -> object:
    return asyncio.run(coro)


def test_refresh_lists_everything_with_tree_shas_gitlinks_dropped_symlinks_kept(tmp_path: Path, source) -> None:
    src, head = source
    repo = listing_repo(tmp_path, LocalRunner(src))
    listing = run(repo.refresh(KEY, head, stop=Stop()))
    assert listing.refetched and listing.bytes_received == 1234
    assert repo.current(KEY) == listing.version_dir and listing.version_dir.parent == layout.listing_dir(tmp_path / "cache", KEY)
    index = RepoIndex(tmp_path / "scratch" / "i.sqlite")
    counts = ListingCounts()
    folders = [f for batch in index_listing(repo.list_tree(listing), index, lambda p: True, counts) for f in batch]
    index.mark_complete()
    want_tree = git(src, "rev-parse", "HEAD:d")
    assert ("d", want_tree) in folders and ("d/f", git(src, "rev-parse", "HEAD:d/f")) in folders
    paths = {k for k, in index.db.execute("SELECT path FROM kept")}
    assert b"link" in paths and b"sub" not in paths  # symlink kept, gitlink dropped
    assert counts.gitlinks == 1 and counts.kept == len(paths)
    modes = dict(index.db.execute("SELECT path, mode FROM kept"))
    assert modes[b"link"] == 0o120000 and modes[b"a.txt"] == 0o100644
    # names: one stored form for git and REST: a valid name is itself (a literal %XX is text), a non-UTF-8 name has none
    assert b"file%20name.txt" in paths and b"p%41/x" in paths and not [p for p in paths if b"bad" in p]
    assert ("p%41", git(src, "rev-parse", "HEAD:p%41")) in folders
    index.close()


def test_same_head_is_no_refetch_and_new_head_seeds_from_current(tmp_path: Path, source) -> None:
    src, head = source
    runner = LocalRunner(src)
    repo = listing_repo(tmp_path, runner)
    first = run(repo.refresh(KEY, head, stop=Stop()))
    again = run(repo.refresh(KEY, head, stop=Stop()))
    assert not again.refetched and again.version_dir == first.version_dir and runner.calls == [head]
    (src / "new.txt").write_text("n")
    git(src, "add", "-A")
    git(src, "commit", "-q", "-m", "2")
    head2 = git(src, "rev-parse", "HEAD")
    before = {p.name: p.stat().st_ino for p in first.version_dir.rglob("*") if p.is_file()}
    second = run(repo.refresh(KEY, head2, stop=Stop()))
    assert second.refetched and second.version_dir != first.version_dir and repo.current(KEY) == second.version_dir
    assert (second.version_dir / SYNCED_REF).read_text().strip() == head2
    assert {t.path for t in repo.list_tree(second)} >= {b"new.txt", b"a.txt"}
    # the kept (previous) version is untouched, byte for byte and inode for inode
    assert before == {p.name: p.stat().st_ino for p in first.version_dir.rglob("*") if p.is_file()}
    assert (first.version_dir / SYNCED_REF).read_text().strip() == head
    # a copy never shares an inode with the version it came from
    inodes_new = {p.stat().st_ino for p in second.version_dir.rglob("*") if p.is_file() and "pack" not in p.name}
    inodes_old = {p.stat().st_ino for p in first.version_dir.rglob("*") if p.is_file() and "pack" not in p.name}
    assert not inodes_new & inodes_old


def test_failed_fetch_leaves_previous_version_current_and_no_staging(tmp_path: Path, source) -> None:
    src, head = source
    runner = LocalRunner(src)
    repo = listing_repo(tmp_path, runner)
    first = run(repo.refresh(KEY, head, stop=Stop()))
    (src / "n2").write_text("2")
    git(src, "add", "-A")
    git(src, "commit", "-q", "-m", "2")
    runner.fail_at = "before"
    with pytest.raises(ListingError) as err:
        run(repo.refresh(KEY, git(src, "rev-parse", "HEAD"), stop=Stop()))
    assert err.value.failure.kind == "http_status"
    assert repo.current(KEY) == first.version_dir
    assert not list((tmp_path / "cache/org1/con1/42/staging").iterdir())
    assert len(list(repo.list_tree(first))) > 0


@pytest.mark.parametrize("fails", [False, True], ids=["published", "failed"])
def test_on_end_runs_before_the_staging_dir_is_removed(tmp_path: Path, source, fails: bool) -> None:
    """A sync run beats the staging dir's owner file while the listing fetch runs; ``on_end`` stops that beat, so it must
    run while the dir is still there, on a published listing and on a failed one alike."""
    from app.connectors.core.base.content_cache import lifecycle

    src, head = source
    runner = LocalRunner(src)
    runner.fail_at = "before" if fails else None
    seen: list[tuple[Path, bool]] = []

    async def on_end(stage: Path) -> None:
        seen.append((stage, layout.owner_file(stage).exists()))

    repo = ListingRepo(tmp_path / "cache", runner, home=tmp_path / "home", claim=lifecycle.claim, on_end=on_end)
    if fails:
        with pytest.raises(ListingError):
            run(repo.refresh(KEY, head, stop=Stop()))
    else:
        run(repo.refresh(KEY, head, stop=Stop()))
    assert len(seen) == 1 and seen[0][1], "on_end ran once, while the staging dir and its owner file were still there"
    assert seen[0][0].parent == tmp_path / "cache/org1/con1/42/staging" and not seen[0][0].exists()


@pytest.mark.parametrize("window", ["after_rename", "pointer_tmp", "pointer_swapped"])
def test_crash_windows_next_refresh_succeeds_and_pointer_names_a_complete_version(tmp_path: Path, source, monkeypatch, window) -> None:
    src, head = source
    repo = listing_repo(tmp_path, LocalRunner(src))
    run(repo.refresh(KEY, head, stop=Stop()))
    (src / "n2").write_text("2")
    git(src, "add", "-A")
    git(src, "commit", "-q", "-m", "2")
    head2 = git(src, "rev-parse", "HEAD")

    class Crash(BaseException):
        pass

    if window == "after_rename":
        monkeypatch.setattr(repo, "_swap_pointer", lambda k, n: (_ for _ in ()).throw(Crash()))
    elif window == "pointer_tmp":
        real = os.replace
        monkeypatch.setattr(gs.os, "replace", lambda a, b: (_ for _ in ()).throw(Crash()) if str(a).endswith(".tmp") else real(a, b))
    else:
        real_swap = repo._swap_pointer

        def swap_then_crash(k, n) -> Never:
            real_swap(k, n)
            raise Crash

        monkeypatch.setattr(repo, "_swap_pointer", swap_then_crash)
    with pytest.raises(Crash):
        run(repo.refresh(KEY, head2, stop=Stop()))
    monkeypatch.undo()
    current = repo.current(KEY)
    assert current is not None and list(repo.list_tree(gs.ListingResult(current, git(src, "rev-parse", "HEAD") if window == "pointer_swapped" else head, True, 0)))
    after = run(repo.refresh(KEY, head2, stop=Stop()))
    assert (after.version_dir / SYNCED_REF).read_text().strip() == head2
    assert repo.current(KEY) == after.version_dir


def test_old_versions_are_left_to_the_sweeper_which_keeps_the_pointer_and_every_reader(tmp_path: Path, source) -> None:
    """B-1: a refresh never removes a version (a concurrent reader may be using it); the sweeper does, honouring
    the pointer and every reader's owner file."""
    from app.connectors.core.base.content_cache import lifecycle
    from app.connectors.core.base.content_cache.sweeper import Sweeper

    src, head = source
    repo = listing_repo(tmp_path, LocalRunner(src))
    first = run(repo.refresh(KEY, head, stop=Stop()))
    reader_file = lifecycle.claim_reader(first.version_dir)  # a reader of the first version, alive (this process)
    for i in range(3):
        (src / f"n{i}").write_text(str(i))
        git(src, "add", "-A")
        git(src, "commit", "-q", "-m", str(i))
        run(repo.refresh(KEY, git(src, "rev-parse", "HEAD"), stop=Stop()))
    base = layout.listing_dir(tmp_path / "cache", KEY)
    assert len([p for p in base.iterdir() if p.name.startswith("v.")]) == 4  # nothing removed by refresh

    async def live(_o, _c) -> str:
        return "ACTIVE"

    sweeper = Sweeper(tmp_path / "cache")
    run(sweeper.run_once(10**12, live))
    left = {p.name for p in base.iterdir() if p.name.startswith("v.")}
    assert left == {first.version_dir.name, repo.current(KEY).name}  # the pointer's and the reader's
    lifecycle.release_reader(reader_file)
    run(sweeper.run_once(10**12, live))
    assert {p.name for p in base.iterdir() if p.name.startswith("v.")} == {repo.current(KEY).name}


def test_list_tree_claims_its_version_while_streaming_and_releases_it(tmp_path: Path, source) -> None:
    from app.connectors.core.base.content_cache import owner

    src, head = source
    repo = listing_repo(tmp_path, LocalRunner(src))
    listing = run(repo.refresh(KEY, head, stop=Stop()))
    gen = repo.list_tree(listing)
    next(gen)
    assert owner.reader_owner_file(listing.version_dir, os.getpid()).exists()
    gen.close()
    assert not owner.reader_owner_file(listing.version_dir, os.getpid()).exists()


def test_pointer_to_garbage_or_missing_dir_means_no_current(tmp_path: Path) -> None:
    repo = listing_repo(tmp_path, None)
    ptr = layout.listing_pointer(tmp_path / "cache", KEY)
    ptr.parent.mkdir(parents=True)
    for text in ("../../etc", "", "g" * 32, "a" * 32):
        ptr.write_text(text)
        assert repo.current(KEY) is None


def test_bad_head_refused(tmp_path: Path) -> None:
    with pytest.raises(ListingError):
        run(listing_repo(tmp_path, None).refresh(KEY, "main", stop=Stop()))


def test_list_tree_runs_read_only_with_no_transport(tmp_path: Path, source, monkeypatch) -> None:
    src, head = source
    repo = listing_repo(tmp_path, LocalRunner(src))
    listing = run(repo.refresh(KEY, head, stop=Stop()))
    seen = {}
    real = subprocess.Popen

    def spy(argv, **kw) -> subprocess.CompletedProcess:
        seen.update(argv=argv, env=kw["env"])
        return real(argv, **kw)

    monkeypatch.setattr(gs.subprocess, "Popen", spy)
    list(repo.list_tree(listing))
    assert seen["env"]["GIT_ALLOW_PROTOCOL"] == "" and seen["env"]["GIT_NO_LAZY_FETCH"] == "1"
    assert "ls-tree" in seen["argv"] and not {"cat-file", "show", "fetch"} & set(seen["argv"])
    assert "protocol.https.allow=never" in seen["argv"]
    assert not git_cli.config_names_a_remote(listing.version_dir)


def test_list_tree_unreadable_repo_raises_and_early_close_kills(tmp_path: Path, source) -> None:
    src, head = source
    repo = listing_repo(tmp_path, LocalRunner(src))
    listing = run(repo.refresh(KEY, head, stop=Stop()))
    gen = repo.list_tree(listing)
    next(gen)
    gen.close()  # must not hang or leak
    bad = gs.ListingResult(tmp_path / "nowhere", head, False, 0)
    with pytest.raises(ListingError):
        list(repo.list_tree(bad))


def test_fetch_argv_negotiation_tip_and_no_token_in_argv_or_url(tmp_path: Path) -> None:
    runner = GitFetchRunner("/usr/bin/git", "https://github.com/o/r.git", lambda: "ghp_SECRET123", tmp_path)
    repo = tmp_path / "r"
    assert not any(a.startswith("--negotiation-tip") for a in runner.git_args(repo, "a" * 40)), "a first fetch has no tip"
    (repo / SYNCED_REF).parent.mkdir(parents=True)
    (repo / SYNCED_REF).write_text("b" * 40)
    argv = runner.git_args(repo, "a" * 40)
    assert f"--negotiation-tip={SYNCED_REF}" in argv and "--no-write-fetch-head" in argv and "--filter=blob:none" in argv
    assert "--depth=1" in argv and "--no-tags" in argv
    # one -c set for every fetch: the hardened pairs plus housekeeping off (the lifecycle's set)
    from app.connectors.core.base.content_cache import lifecycle

    lifecycle.require_housekeeping_off([tuple(a.split("=", 1)) for a in argv if "=" in a and not a.startswith("-")])
    assert not any("SECRET" in a for a in argv) and not any("@" in a for a in argv)
    env = runner.env()
    assert "SECRET" not in "".join(argv) and env["GIT_CONFIG_KEY_0"] == "http.https://github.com/o/r.git.extraHeader"
    assert env["GIT_NO_LAZY_FETCH"] == "1"
    assert "GIT_TRACE" not in env and "GIT_CURL_VERBOSE" not in env and "HTTPS_PROXY" not in env
    assert "GIT_CONFIG_KEY_0" not in GitFetchRunner("g", "https://x/y", lambda: None, tmp_path).env()


def test_fetch_runner_stop_kills_the_child(tmp_path: Path) -> None:
    sleeper = tmp_path / "git"
    sleeper.write_text("#!/bin/sh\nsleep 60\n")
    sleeper.chmod(0o755)

    class Stopper:
        def reason(self) -> str:
            return "event"

    repo = tmp_path / "r"
    repo.mkdir()
    spawned = []
    runner = GitFetchRunner(str(sleeper), "https://x/y", lambda: None, tmp_path, tick_s=0.05,
                            on_spawn=lambda d, pid: spawned.append((d, pid)))
    res = run(runner(repo, "a" * 40, stop=Stopper()))
    assert res.failure == git_cli.GitFailure("stopped")
    assert spawned and spawned[0][0] == repo  # the owner hook saw the spawn


# --- names -------------------------------------------------------------------------------------------------

def entries_for(paths) -> Iterator[git_cli.TreeEntry]:
    for i, p in enumerate(paths):
        yield git_cli.TreeEntry(b"100644", b"blob", b"%040x" % i, p)


def test_a_name_is_stored_as_it_is_and_one_with_no_stored_form_is_left_out(tmp_path: Path) -> None:
    """M1: ``My%20File.md`` is stored as ``My%20File.md`` (what REST stores), not ``My%2520File.md``; a name that is not UTF-8 is
    left out, as REST leaves out the names it degrades."""
    names = [b"a%FF", b"p%41", b"p%41/x", b"file%20name.txt", b"x\x1b[31m", b"Case", b"case", b"a\xff", b"p%41/\xff"]
    index = RepoIndex(tmp_path / "i.sqlite")
    counts = ListingCounts()
    list(index_listing(entries_for(names), index, lambda p: True, counts))
    stored = {bytes(p) for p, in index.db.execute("SELECT path FROM kept")}
    assert stored == {b"a%FF", b"p%41", b"p%41/x", b"file%20name.txt", b"x\x1b[31m", b"Case", b"case"}
    assert counts.excluded == 2
    index.close()


def test_path_policy_sees_raw_bytes_and_excluded_counted(tmp_path: Path) -> None:
    seen = []
    index = RepoIndex(tmp_path / "i.sqlite")
    counts = ListingCounts()
    list(index_listing(entries_for([b"keep%41", b"drop", b"lost\xff"]), index, lambda p: seen.append(p) or p != b"drop", counts))
    assert seen == [b"keep%41", b"drop"], "the policy sees the name as git has it; a name with no stored form is not judged"
    assert counts.kept == 1 and counts.excluded == 2
    index.close()


# --- Trees API fallback: keep on doubt ------------------------------------------------------------------------------

def test_api_entries_are_stored_like_git_and_lossy_paths_skipped() -> None:
    got = list(api_kept_entries([("a/b.txt", "1" * 40, "100644"), ("file%20name.txt", "2" * 40, "100644"),
                                 ("bad�.txt", "3" * 40, "100644"), ("l", "4" * 40, "120000"), ("x", "5" * 40, "100755")],
                                lambda p: True))
    assert [(k.path, k.mode) for k in got] == [(b"a/b.txt", 0o100644), (b"file%20name.txt", 0o100644), (b"l", 0o120000), (b"x", 0o100755)]


def test_git_and_api_listings_agree_on_a_percent_name_so_alternating_modes_neither_churn_nor_leave_a_duplicate(tmp_path: Path) -> None:
    """M1: git -> API -> git over ``docs/My%20File.md``: one stored path in both modes, so the stored record is held (not pruned,
    not re-created) whichever listing runs, and deleting the file prunes exactly it."""
    from app.connectors.core.base.content_cache.types import StoredRow

    path = b"docs/My%20File.md"
    stored = [StoredRow("r1", path, "1" * 40, "COMPLETED", False, False, None, "CONNECTOR", "1" * 40, None, path.decode())]
    for mode in ("git", "api"):
        index = RepoIndex(tmp_path / f"{mode}.sqlite")
        if mode == "git":
            list(index_listing(iter([git_cli.TreeEntry(b"100644", b"blob", b"1" * 40, path)]), index, lambda p: True, ListingCounts()))
        else:
            index.add_kept(api_kept_entries([(path.decode(), "1" * 40, "100644")], lambda p: True))
        index.add_stored(stored)
        index.mark_complete()
        assert [r.path for r in index.prune_set()] == [], f"{mode}: the record was pruned"
        decided = {e.path: d for d, e in index.classify(lambda k, s: s is None) if d is not Decision.PRUNE}
        assert decided == {path: Decision.SKIP_UNCHANGED}, f"{mode}: the unchanged record was not skipped: {decided}"
        index.close()
    gone = RepoIndex(tmp_path / "gone.sqlite")
    gone.add_stored(stored)
    gone.mark_complete()
    assert [r.path for r in gone.prune_set()] == [path], "deleting the file did not prune its record"
    gone.close()


# --- memory -------------------------------------------------------------------------------------------------

STREAM = """
import resource, shutil, sys, tempfile
from pathlib import Path
from app.connectors.core.base.content_cache.repo_index import RepoIndex
from app.connectors.sources.github_teams.git_source import ListingCounts, index_listing
from harness_core.repos.git_cli import TreeEntry
n = int(sys.argv[1])
def gen():
    for i in range(n):
        yield TreeEntry(b"100644", b"blob", b"%040x" % i, b"d%d/f%d.c" % (i % 1000, i))
d = Path(tempfile.mkdtemp())
ix = RepoIndex(d / "i.sqlite")
base = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
list(index_listing(gen(), ix, lambda p: True, ListingCounts()))
print((resource.getrusage(resource.RUSAGE_SELF).ru_maxrss - base) // 1024)
ix.close()
shutil.rmtree(d)
"""


@pytest.mark.parametrize("n", [100_000, 1_000_000])
def test_streamed_listing_memory_is_flat(n) -> None:
    out = subprocess.run([sys.executable, "-c", STREAM, str(n)], capture_output=True, text=True, check=True, timeout=600,
                         env={"PYTHONPATH": os.pathsep.join(sys.path), "PATH": "/usr/bin:/bin", "TMPDIR": os.environ.get("TMPDIR", "/tmp")})
    assert int(out.stdout.strip()) <= 64


# --- B-1: a refresh is verified before it is published, and an older head never replaces a newer one ----------------------


class GatedRunner(LocalRunner):
    """A ``LocalRunner`` whose fetch waits for ``gate`` first: the run is held between its start and its publish."""

    def __init__(self, source: Path, gate: asyncio.Event | None = None) -> None:
        super().__init__(source)
        self.gate = gate

    async def __call__(self, repo: Path, sha: str, *, stop) -> FetchResult:
        if self.gate is not None:
            await self.gate.wait()
        return await super().__call__(repo, sha, stop=stop)


def second_commit(src: Path) -> str:
    (src / "new.txt").write_text("new\n")
    git(src, "add", "-A")
    git(src, "commit", "-q", "-m", "second")
    return git(src, "rev-parse", "HEAD")


def test_a_copy_that_fails_the_fsck_is_a_failed_fetch_and_publishes_nothing(tmp_path: Path, source) -> None:
    src, head = source
    repo = listing_repo(tmp_path, LocalRunner(src))
    called: list[Path] = []

    async def fsck(work: Path) -> None:
        called.append(work)
        raise ListingError(git_cli.GitFailure("fsck", "missing"))

    repo._fsck = fsck  # type: ignore[method-assign]
    with pytest.raises(ListingError) as err:
        run(repo.refresh(KEY, head, stop=Stop()))
    assert err.value.failure.kind == "fsck" and called, "the staging copy is checked before it is published"
    assert repo.current(KEY) is None, "a copy that failed its check was published"
    assert not list(layout.staging_dir(tmp_path / "cache", KEY, "x").parent.glob("*")), "staging was left behind"


def test_the_real_fsck_rejects_a_copy_with_a_missing_tree_and_publishes_nothing(tmp_path: Path, source) -> None:
    """The check is real: remove a tree object of the fetched copy and the refresh fails closed."""
    src, head = source

    class Damaging(LocalRunner):
        async def __call__(self, repo: Path, sha: str, *, stop: Stop) -> FetchResult:
            result = await super().__call__(repo, sha, stop=stop)
            subprocess.run(["git", "--git-dir", str(repo), "repack", "-adq"], env=ENV, check=True)
            for pack in (repo / "objects" / "pack").glob("*.promisor"):
                pack.unlink()  # not a promised gap any more: a missing object is damage
            for f in (repo / "objects" / "pack").glob("*.pack"):
                f.chmod(0o644)
                data = bytearray(f.read_bytes())
                data[len(data) // 2] ^= 0xFF
                f.write_bytes(bytes(data))
            return result

    repo = listing_repo(tmp_path, Damaging(src))
    with pytest.raises(ListingError):
        run(repo.refresh(KEY, head, stop=Stop()))
    assert repo.current(KEY) is None


def test_a_missing_tree_below_a_promisor_object_is_caught_at_validation_not_by_fsck(tmp_path: Path, source) -> None:
    """Review thread: fsck skips the children of a promisor object, so a server that sends a promisor tree and omits one child
    tree passes it. The fixture keeps the commit and every tree but one descendant, in one promisor pack (the production state),
    and the refresh must fail at the tree walk (``missing_tree``), not at some earlier step."""
    src, head = source

    class Gapped(LocalRunner):
        async def __call__(self, repo: Path, sha: str, *, stop: Stop) -> FetchResult:
            result = await super().__call__(repo, sha, stop=stop)
            git_dir = ["git", "--git-dir", str(repo)]
            listed = subprocess.run([*git_dir, "rev-list", "--objects", "--no-object-names", sha], env=ENV, check=True, capture_output=True, text=True).stdout
            target = subprocess.run([*git_dir, "rev-parse", f"{sha}:d/f"], env=ENV, check=True, capture_output=True, text=True).stdout.strip()
            keep = [line.split()[0] for line in listed.splitlines() if line.split()[0] != target]
            for old in list((repo / "objects" / "pack").glob("*")):
                old.chmod(0o644)
            subprocess.run([*git_dir, "pack-objects", "-q", str(repo / "objects" / "pack" / "gapped")], env=ENV, check=True, input="\n".join(keep) + "\n", text=True, capture_output=True)
            for old in (repo / "objects" / "pack").glob("pack-*"):
                old.unlink()
            for pack in (repo / "objects" / "pack").glob("gapped-*.pack"):
                pack.with_suffix(".promisor").write_text("")
            return result

    repo = listing_repo(tmp_path, Gapped(src))
    with pytest.raises(ListingError) as err:
        run(repo.refresh(KEY, head, stop=Stop()))
    assert err.value.failure.detail == "missing_tree", err.value.failure
    assert repo.current(KEY) is None


def test_the_real_fsck_passes_on_a_good_refresh_and_the_pointer_is_durable(tmp_path: Path, source, monkeypatch) -> None:
    src, head = source
    synced: list[int] = []
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (synced.append(fd), real_fsync(fd))[1])
    repo = listing_repo(tmp_path, LocalRunner(src))
    listing = run(repo.refresh(KEY, head, stop=Stop()))
    assert repo.current(KEY) == listing.version_dir
    assert synced, "the pointer's bytes are fsynced before the rename"


def test_the_pointer_file_is_synced_before_it_replaces_the_old_one_and_its_directory_after(tmp_path: Path, monkeypatch) -> None:
    """Review thread: record which descriptor is synced and when the pointer is replaced: the temporary file's bytes first, the
    rename, then the directory."""
    from pathlib import Path as P

    src_repo = listing_repo(tmp_path, LocalRunner(tmp_path))
    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def fsync(fd: int) -> None:
        events.append("fsync:" + ("dir" if P(os.readlink(f"/proc/self/fd/{fd}")).is_dir() else "file"))
        real_fsync(fd)

    def replace(a: object, b: object) -> None:
        events.append("replace")
        real_replace(a, b)

    monkeypatch.setattr(os, "fsync", fsync)
    monkeypatch.setattr(os, "replace", replace)
    layout.listing_pointer(tmp_path / "cache", KEY).parent.mkdir(parents=True, exist_ok=True)
    src_repo._swap_pointer(KEY, "v.abc")
    assert events == ["fsync:file", "replace", "fsync:dir"], events


def test_a_run_that_read_an_older_head_does_not_replace_the_pointer_of_a_newer_one(tmp_path: Path, source) -> None:
    src, head1 = source
    head2 = second_commit(src)
    gate = asyncio.Event()
    slow = ListingRepo(tmp_path / "cache", GatedRunner(src, gate), home=tmp_path / "home", clock=lambda: 100.0)
    fast = ListingRepo(tmp_path / "cache", GatedRunner(src), home=tmp_path / "home", clock=lambda: 200.0)

    async def both() -> tuple[ListingResult, ListingResult]:
        first = asyncio.ensure_future(slow.refresh(KEY, head1, stop=Stop()))  # read its head first, publishes last
        await asyncio.sleep(0.05)
        newer = await fast.refresh(KEY, head2, stop=Stop())
        gate.set()
        return await first, newer

    older, newer = run(both())
    assert fast.current(KEY) == newer.version_dir, "the older head replaced the newer one"
    assert older.version_dir != newer.version_dir and older.version_dir.is_dir(), "the older run still lists from its own version"
    assert (older.version_dir / SYNCED_REF).read_text().strip() == head1


def test_a_run_that_read_a_newer_head_replaces_the_pointer_of_an_older_one_that_finished_first(tmp_path: Path, source) -> None:
    src, head1 = source
    head2 = second_commit(src)
    gate = asyncio.Event()
    slow = ListingRepo(tmp_path / "cache", GatedRunner(src, gate), home=tmp_path / "home", clock=lambda: 200.0)
    fast = ListingRepo(tmp_path / "cache", GatedRunner(src), home=tmp_path / "home", clock=lambda: 100.0)

    async def both() -> ListingResult:
        first = asyncio.ensure_future(slow.refresh(KEY, head2, stop=Stop()))
        await asyncio.sleep(0.05)
        await fast.refresh(KEY, head1, stop=Stop())
        gate.set()
        return await first

    newer = run(both())
    assert slow.current(KEY) == newer.version_dir and (newer.version_dir / SYNCED_REF).read_text().strip() == head2


# --- the listing never blocks the event loop -----------------------------------------------------------------

FAKE_LS_TREE = """#!/usr/bin/env python3
import sys
n = int(sys.argv[-1])
out = sys.stdout.buffer
for start in range(0, n, 20000):
    out.write(b"".join(b"100644 blob %040x\\td%d/f%d.c\\0" % (i, i % 1000, i) for i in range(start, min(n, start + 20000))))
    out.flush()
"""


async def test_the_listing_does_not_stall_the_event_loop(tmp_path: Path) -> None:
    """The listing is read, parsed and indexed in a worker thread: while that worker is held inside the index write, the event loop
    still runs a task (that releases it). Read on the loop, the loop could never reach the release and the wait times out. No
    minimum listing duration is needed: the worker is held at a controlled point."""
    import threading

    fake = tmp_path / "fake-git"
    fake.write_text(FAKE_LS_TREE)
    fake.chmod(0o755)
    version = tmp_path / "v.git"
    version.mkdir()
    repo = ListingRepo(tmp_path / "cache", None, git_bin=str(fake), home=tmp_path / "home")  # type: ignore[arg-type]
    (tmp_path / "scratch").mkdir(mode=0o700)
    index = RepoIndex(tmp_path / "scratch" / "i.sqlite")
    held = threading.Event()
    released = threading.Event()
    answered: list[bool] = []
    real_add = index.add_kept

    def gated(entries: object) -> None:
        if not held.is_set():
            held.set()
            answered.append(released.wait(30))  # the worker waits here for the loop's task
        real_add(entries)  # type: ignore[arg-type]

    index.add_kept = gated  # type: ignore[method-assign]

    async def releaser() -> None:
        while not held.is_set():  # noqa: ASYNC110 - waits for a thread
            await asyncio.sleep(0.01)
        released.set()  # runs only if the loop is free while the worker is inside the write

    task = asyncio.ensure_future(releaser())
    counts = ListingCounts()
    listing = gs.ListingResult(version, "50000", False, 0)
    async for _batch in gs.stream_listing(repo, listing, index, lambda raw: True, counts):
        pass
    await task
    index.close()
    assert counts.kept == 50_000
    assert answered == [True], "the event loop did not run while the listing worker was inside the index write"


async def test_a_listing_that_writes_a_lot_to_stderr_cannot_block_on_the_pipe(tmp_path: Path) -> None:
    """git's stderr is read while its stdout is (a 64 KiB pipe would otherwise stop it before it wrote a byte of
    output); only the last bytes are kept, and the failure class comes from git's own words."""
    fake = tmp_path / "fake-git"
    fake.write_text(
        "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('x' * 500000)\nsys.stderr.write('\\nfatal: not a git repository\\n')\n"
        "sys.stderr.flush()\nsys.stdout.buffer.write(b'100644 blob ' + b'a' * 40 + b'\\tf\\0')\nsys.exit(128)\n"
    )
    fake.chmod(0o755)
    version = tmp_path / "v.git"
    version.mkdir()
    repo = ListingRepo(tmp_path / "cache", None, git_bin=str(fake), home=tmp_path / "home")  # type: ignore[arg-type]
    listing = gs.ListingResult(version, "a" * 40, False, 0)
    with pytest.raises(ListingError):
        await asyncio.wait_for(asyncio.to_thread(lambda: list(repo.list_tree(listing))), 30)


def test_a_listing_repository_that_names_a_remote_is_never_published(tmp_path: Path, source) -> None:
    """after every fetch the config is checked; a remote URL in it (which a lazy fetch could follow) fails the refresh."""
    src, head = source

    class Leaky(LocalRunner):
        async def __call__(self, repo: Path, sha: str, *, stop: Stop) -> FetchResult:
            result = await super().__call__(repo, sha, stop=stop)
            git(repo, "config", "remote.origin.url", "https://example.invalid/x.git")
            return result

    repo = listing_repo(tmp_path, Leaky(src))
    with pytest.raises(ListingError):
        run(repo.refresh(KEY, head, stop=Stop()))
    assert repo.current(KEY) is None


def test_the_diff_tree_mapping_on_a_real_repository_covers_every_change_shape(tmp_path: Path) -> None:
    """mode-only change (no record change), file to symlink and back (a modify), gitlink added or removed (not a
    file), file to gitlink (a delete), gitlink to file (an add), file to directory and back."""
    repo = tmp_path / "r.git"
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)

    def g(*args: str, data: bytes | None = None) -> str:
        return subprocess.run(["git", f"--git-dir={repo}", *args], input=data, capture_output=True, check=True, env=ENV).stdout.decode().strip()

    one, two, link = g("hash-object", "-w", "--stdin", data=b"one\n"), g("hash-object", "-w", "--stdin", data=b"two\n"), g("hash-object", "-w", "--stdin", data=b"one")
    sub = "1" * 40

    def commit(lines: list[str], parent: str | None = None) -> str:
        stream = "commit refs/heads/main\ncommitter q <q@q> 0 +0000\ndata 1\nx\n" + (f"from {parent}\n" if parent else "") + "deleteall\n"
        g("fast-import", "--quiet", "--force", data=(stream + "".join(f"{line}\n" for line in lines) + "\n").encode())
        return g("rev-parse", "refs/heads/main")

    old = commit([f"M 100644 {one} modeonly", f"M 100644 {one} tolink", f"M 120000 {link} tofile", f"M 160000 {sub} gl_removed",
                  f"M 100644 {one} file_to_gl", f"M 160000 {sub} gl_to_file", f"M 100644 {one} f2d", f"M 100644 {one} d2f/inner", f"M 100644 {one} same"])
    new = commit([f"M 100755 {one} modeonly", f"M 120000 {one} tolink", f"M 100644 {link} tofile", f"M 160000 {sub} gl_added",
                  f"M 160000 {sub} file_to_gl", f"M 100644 {two} gl_to_file", f"M 100644 {one} f2d/child", f"M 100644 {one} d2f", f"M 100644 {one} same"], old)
    lr = ListingRepo(tmp_path, None, git_bin="/usr/bin/git", home=tmp_path)  # type: ignore[arg-type]
    deletes, adds, modifies = gs.map_diff(lr.diff_tree(gs.ListingResult(repo, new, False, 0), old))
    assert set(deletes) == {"file_to_gl", "f2d", "d2f/inner"}
    assert set(adds) == {"gl_to_file", "f2d/child", "d2f"}
    assert set(modifies) == {"tolink", "tofile"}


async def test_off_loop_waits_for_the_worker_inside_next_before_it_closes_the_stream() -> None:
    """Review thread: cancelling the consumer while a worker is inside ``next`` must not close the stream (and let the caller
    remove the index it writes into) until that worker has returned: the kill ends the command, then the worker is awaited."""
    import threading

    from app.connectors.sources.github_teams.git_source import off_loop

    events: list[str] = []
    release = threading.Event()
    inside = threading.Event()

    class Stream:
        def __iter__(self) -> Stream:
            return self

        def __next__(self) -> int:
            inside.set()
            release.wait(10)
            events.append("worker returned")
            return 1

        def close(self) -> None:
            events.append("closed")

    def kill() -> None:
        events.append("killed")
        release.set()

    async def consume() -> None:
        async for _ in off_loop(Stream(), kill=kill):
            pass

    task = asyncio.ensure_future(consume())
    while not inside.is_set():  # noqa: ASYNC110 - waits for a thread
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events == ["killed", "worker returned", "closed"], events


def _pack_and_object_counts(version: Path) -> tuple[int, int]:
    packs = len(list((version / "objects" / "pack").glob("*.pack")))
    in_pack = int(next(line.split()[1] for line in git(version, "count-objects", "-v").splitlines() if line.startswith("in-pack:")))
    return packs, in_pack


def test_the_listing_repository_does_not_grow_with_the_number_of_syncs(tmp_path: Path) -> None:
    """Every sync adds a pack to the copy it was seeded from; nothing compacted it, so 30 syncs held 30
    packs and every old tree for ever, and each sync's copy and fsck grew with the history. The refresh now compacts the staging copy
    once its pack count passes what the head's size warrants: the pack count stays logarithmic in the objects held and the
    objects held stay near the head's own."""
    files = {b"a.txt": b"a"} | {b"d%d/f%d.txt" % (i % 40, i): b"x%d" % i for i in range(400)}
    src, head = make_source(tmp_path, files)
    repo = listing_repo(tmp_path, LocalRunner(src))
    run(repo.refresh(KEY, head, stop=Stop()))
    base_packs, base_objects = _pack_and_object_counts(repo.current(KEY))
    worst_packs = worst_objects = 0
    seen_objects: list[int] = []
    for i in range(30):
        (src / f"d{i % 40}" / f"f{i}.txt").write_text(f"changed {i}\n")  # one tree and one blob change per sync
        git(src, "add", "-A")
        git(src, "commit", "-q", "-m", f"c{i}")
        before_head = git(repo.current(KEY), "rev-parse", SYNCED_REF)
        run(repo.refresh(KEY, git(src, "rev-parse", "HEAD"), stop=Stop()))
        assert subprocess.run(["git", "-C", str(repo.current(KEY)), "cat-file", "-e", f"{before_head}^{{tree}}"], env=ENV).returncode == 0, (
            "the head the last sync listed was compacted away: the next delta would lose its base"
        )
        packs, objects = _pack_and_object_counts(repo.current(KEY))
        worst_packs = max(worst_packs, packs)
        worst_objects = max(worst_objects, objects)
        seen_objects.append(objects)
    assert worst_packs <= 8, f"{worst_packs} packs after 30 syncs"
    # a fetch of the head brings its trees again, so a few packs hold a few copies; without compaction 30 syncs hold 30 of them
    assert worst_objects <= 6 * base_objects, f"{worst_objects} objects at most over 30 syncs, the head has about {base_objects}"
    assert min(seen_objects[10:]) <= base_objects + 10, f"the copy was never compacted down to the head's objects: {seen_objects}"
    # the compacted copy is still a complete listing
    assert any(True for _ in repo.list_tree(ListingResult(repo.current(KEY), git(src, "rev-parse", "HEAD"), False, 0)))
