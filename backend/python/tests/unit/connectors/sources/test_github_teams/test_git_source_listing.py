"""The listing half of the git source: versioned listing dirs, streamed ls-tree into the RepoIndex, name encoding."""
from __future__ import annotations

import asyncio
import os
import random
import subprocess
import sys
from pathlib import Path

import pytest

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.repo_index import RepoIndex
from app.connectors.core.base.content_cache.types import Decision, RepoKey, decode_path
from app.connectors.sources.github_teams import git_source as gs
from app.connectors.sources.github_teams.git_source import (
    SYNCED_REF,
    FetchResult,
    GitFetchRunner,
    ListingCounts,
    ListingError,
    ListingRepo,
    api_kept_entries,
    doubtful_path,
    index_listing,
)
from harness_core.repos import git_cli

KEY = RepoKey("org1", "con1", "42")
ENV = {"PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1",
       "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"}


def git(repo: Path, *args: str, stdin: bytes | None = None) -> str:
    out = subprocess.run(["git", "-C", str(repo), *args], env=ENV, input=stdin, capture_output=True, check=True)
    return out.stdout.decode().strip()


class Stop:
    def reason(self):
        return None


class LocalRunner:
    """Fetches from a local source repository over file://, shaped like the production fetch."""

    def __init__(self, source: Path):
        self.source, self.calls, self.fail_at = source, [], None

    async def __call__(self, repo: Path, sha: str, *, stop):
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
def source(tmp_path: Path):
    return make_source(tmp_path, FILES)


def run(coro):
    return asyncio.run(coro)


def test_refresh_lists_everything_with_tree_shas_gitlinks_dropped_symlinks_kept(tmp_path: Path, source):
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
    # names: invalid byte and %XX are encoded, round trip to the raw bytes
    assert b"bad%FF.txt" in paths and b"file%2520name.txt" in paths and b"p%2541/x" in paths
    assert {decode_path(p) for p in paths} >= {b"bad\xff.txt", b"file%20name.txt", b"p%41/x"}
    assert ("p%2541", git(src, "rev-parse", "HEAD:p%41")) in folders
    index.close()


def test_same_head_is_no_refetch_and_new_head_seeds_from_current(tmp_path: Path, source):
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
    # the kept (previous) version is untouched, byte for byte and inode for inode (TG-12, TG-48)
    assert before == {p.name: p.stat().st_ino for p in first.version_dir.rglob("*") if p.is_file()}
    assert (first.version_dir / SYNCED_REF).read_text().strip() == head
    # TG-48: a copy never shares an inode with the version it came from
    inodes_new = {p.stat().st_ino for p in second.version_dir.rglob("*") if p.is_file() and "pack" not in p.name}
    inodes_old = {p.stat().st_ino for p in first.version_dir.rglob("*") if p.is_file() and "pack" not in p.name}
    assert not inodes_new & inodes_old


def test_failed_fetch_leaves_previous_version_current_and_no_staging(tmp_path: Path, source):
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


@pytest.mark.parametrize("window", ["after_rename", "pointer_tmp", "pointer_swapped"])
def test_crash_windows_next_refresh_succeeds_and_pointer_names_a_complete_version(tmp_path: Path, source, monkeypatch, window):
    src, head = source
    repo = listing_repo(tmp_path, LocalRunner(src))
    first = run(repo.refresh(KEY, head, stop=Stop()))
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

        def swap_then_crash(k, n):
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


def test_old_versions_are_left_to_the_sweeper_which_keeps_the_pointer_and_every_reader(tmp_path: Path, source):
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

    async def live(_o, _c):
        return "ACTIVE"

    sweeper = Sweeper(tmp_path / "cache")
    run(sweeper.run_once(10**12, live))
    left = {p.name for p in base.iterdir() if p.name.startswith("v.")}
    assert left == {first.version_dir.name, repo.current(KEY).name}  # the pointer's and the reader's
    lifecycle.release_reader(reader_file)
    run(sweeper.run_once(10**12, live))
    assert {p.name for p in base.iterdir() if p.name.startswith("v.")} == {repo.current(KEY).name}


def test_list_tree_claims_its_version_while_streaming_and_releases_it(tmp_path: Path, source):
    from app.connectors.core.base.content_cache import owner

    src, head = source
    repo = listing_repo(tmp_path, LocalRunner(src))
    listing = run(repo.refresh(KEY, head, stop=Stop()))
    gen = repo.list_tree(listing)
    next(gen)
    assert owner.reader_owner_file(listing.version_dir, os.getpid()).exists()
    gen.close()
    assert not owner.reader_owner_file(listing.version_dir, os.getpid()).exists()


def test_pointer_to_garbage_or_missing_dir_means_no_current(tmp_path: Path):
    repo = listing_repo(tmp_path, None)
    ptr = layout.listing_pointer(tmp_path / "cache", KEY)
    ptr.parent.mkdir(parents=True)
    for text in ("../../etc", "", "g" * 32, "a" * 32):
        ptr.write_text(text)
        assert repo.current(KEY) is None


def test_bad_head_refused(tmp_path: Path):
    with pytest.raises(ListingError):
        run(listing_repo(tmp_path, None).refresh(KEY, "main", stop=Stop()))


def test_list_tree_runs_read_only_with_no_transport(tmp_path: Path, source, monkeypatch):
    src, head = source
    repo = listing_repo(tmp_path, LocalRunner(src))
    listing = run(repo.refresh(KEY, head, stop=Stop()))
    seen = {}
    real = subprocess.Popen

    def spy(argv, **kw):
        seen.update(argv=argv, env=kw["env"])
        return real(argv, **kw)

    monkeypatch.setattr(gs.subprocess, "Popen", spy)
    list(repo.list_tree(listing))
    assert seen["env"]["GIT_ALLOW_PROTOCOL"] == "" and seen["env"]["GIT_NO_LAZY_FETCH"] == "1"
    assert "ls-tree" in seen["argv"] and not {"cat-file", "show", "fetch"} & set(seen["argv"])
    assert "protocol.https.allow=never" in seen["argv"]
    assert not git_cli.config_names_a_remote(listing.version_dir)


def test_list_tree_unreadable_repo_raises_and_early_close_kills(tmp_path: Path, source):
    src, head = source
    repo = listing_repo(tmp_path, LocalRunner(src))
    listing = run(repo.refresh(KEY, head, stop=Stop()))
    gen = repo.list_tree(listing)
    next(gen)
    gen.close()  # must not hang or leak
    bad = gs.ListingResult(tmp_path / "nowhere", head, False, 0)
    with pytest.raises(ListingError):
        list(repo.list_tree(bad))


def test_fetch_argv_negotiation_tip_and_no_token_in_argv_or_url(tmp_path: Path):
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


def test_fetch_runner_stop_kills_the_child(tmp_path: Path):
    sleeper = tmp_path / "git"
    sleeper.write_text("#!/bin/sh\nsleep 60\n")
    sleeper.chmod(0o755)

    class Stopper:
        def reason(self):
            return "event"

    repo = tmp_path / "r"
    repo.mkdir()
    spawned = []
    runner = GitFetchRunner(str(sleeper), "https://x/y", lambda: None, tmp_path, tick_s=0.05,
                            on_spawn=lambda d, pid: spawned.append((d, pid)))
    res = run(runner(repo, "a" * 40, stop=Stopper()))
    assert res.failure == git_cli.GitFailure("stopped")
    assert spawned and spawned[0][0] == repo  # the owner hook saw the spawn


# --- names (TG-37) -------------------------------------------------------------------------------------------------

def entries_for(paths):
    for i, p in enumerate(paths):
        yield git_cli.TreeEntry(b"100644", b"blob", b"%040x" % i, p)


def test_hostile_names_distinct_and_escaped(tmp_path: Path):
    names = [b"a%FF", b"a\xff", b"p%41", b"p%41/\xff", b"file%20name.txt", b"x\x1b[31m", b"x\nz", b"Case", b"case"]
    index = RepoIndex(tmp_path / "i.sqlite")
    list(index_listing(entries_for(names), index, lambda p: True, ListingCounts()))
    stored = [bytes(p) for p, in index.db.execute("SELECT path FROM kept")]
    assert len(set(stored)) == len(names)
    assert b"a%25FF" in stored and b"a%FF" in stored
    for p in stored:
        p.decode("utf-8")  # the stored form is always valid UTF-8
    index.close()


def test_path_policy_sees_raw_bytes_and_excluded_counted(tmp_path: Path):
    seen = []
    index = RepoIndex(tmp_path / "i.sqlite")
    counts = ListingCounts()
    list(index_listing(entries_for([b"keep\xff", b"drop"]), index, lambda p: seen.append(p) or p != b"drop", counts))
    assert seen == [b"keep\xff", b"drop"] and counts.kept == 1 and counts.excluded == 1
    index.close()


@pytest.mark.parametrize("seed", [4242, 90210, 777001])
def test_listing_generator_end_to_end_no_collisions(tmp_path: Path, seed: int):
    rng = random.Random(seed)
    alpha = [b"%", b"4", b"1", b"F", b"a", b"/", "é".encode(), b"\xff", b"\x80", b" "]
    raws = set()
    for _ in range(8000):
        parts = [c for c in b"".join(rng.choice(alpha) for _ in range(rng.randint(1, 8))).split(b"/") if c]
        if parts:
            raws.add(b"/".join(parts))
    index = RepoIndex(tmp_path / "i.sqlite")
    list(index_listing(entries_for(sorted(raws)), index, lambda p: True, ListingCounts(), batch=1000))
    stored = [bytes(p) for p, in index.db.execute("SELECT path FROM kept")]
    assert len(stored) == len(raws) and {decode_path(p) for p in stored} == raws
    index.close()


# --- Trees API fallback: keep on doubt ------------------------------------------------------------------------------

def test_api_entries_encoded_like_git_and_lossy_paths_skipped():
    got = list(api_kept_entries([("a/b.txt", "1" * 40, "100644"), ("file%20name.txt", "2" * 40, "100644"),
                                 ("bad�.txt", "3" * 40, "100644"), ("l", "4" * 40, "120000"), ("x", "5" * 40, "100755")],
                                lambda p: True))
    assert [(k.path, k.mode) for k in got] == [(b"a/b.txt", 0o100644), (b"file%2520name.txt", 0o100644), (b"l", 0o120000), (b"x", 0o100755)]


@pytest.mark.parametrize("path,doubt", [(b"a%FF", True), (b"p%2541/x", True), (b"a\xef\xbf\xbdb", True), (b"plain/ok.txt", False), (b"100%", False)])
def test_doubtful_path(path, doubt):
    assert doubtful_path(path) is doubt


def test_fallback_alternation_does_not_flip_flop(tmp_path: Path):
    """git -> API -> git: a record stored in git mode under an encoded name is never pruned or re-created by the API run."""
    from app.connectors.core.base.content_cache.types import StoredRow
    stored = [StoredRow("r1", b"a%FF", "1" * 40, "COMPLETED", False, False, None, "CONNECTOR", "1" * 40, None, "a%FF"),
              StoredRow("r2", b"gone.txt", "2" * 40, "COMPLETED", False, False, None, "CONNECTOR", "2" * 40, None, "gone.txt")]
    index = RepoIndex(tmp_path / "i.sqlite")
    index.add_kept(api_kept_entries([("a�", "1" * 40, "100644"), ("other", "3" * 40, "100644")], lambda p: True))
    index.add_stored(stored)
    index.mark_complete()
    pruned = [r.path for r in index.prune_set() if not doubtful_path(r.path)]
    assert pruned == [b"gone.txt"]  # the encoded record is kept; the lossy API entry created nothing
    assert [d for d, _ in index.classify(lambda k, s: True) if d is Decision.HOLD] == [Decision.HOLD]
    index.close()


# --- memory (TG-22) -------------------------------------------------------------------------------------------------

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
def test_streamed_listing_memory_is_flat(n):
    out = subprocess.run([sys.executable, "-c", STREAM, str(n)], capture_output=True, text=True, check=True, timeout=600,
                         env={"PYTHONPATH": os.pathsep.join(sys.path), "PATH": "/usr/bin:/bin", "TMPDIR": os.environ.get("TMPDIR", "/tmp")})
    assert int(out.stdout.strip()) <= 64
