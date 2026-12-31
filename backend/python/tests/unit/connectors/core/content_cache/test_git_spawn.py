"""The spawn chain and hostile-repository settings of the content fetch."""

import asyncio
import errno
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path

import certifi
import pytest

from app.connectors.core.base.content_cache import content_fetch, git_spawn, size_budget
from app.connectors.core.base.content_cache.git_spawn import (
    UnsafeRepository,
    assert_readable,
    fetch_config,
    fetch_env,
    fsck_args,
    not_our_ref_sha,
    run_git,
    spawn_argv,
    ulimit_blocks,
)
from app.connectors.sources.github_teams.git_source import ListingError, ListingRepo
from harness_core.repos.git_cli import GitFailure
from harness_core.repos.git_cli import classify_failure as classify
from tests.support.eventually import until
from tests.support.setpriv import needs_setpriv


def test_ulimit_is_counted_in_512_byte_blocks() -> None:
    assert ulimit_blocks(5120) == 10 and ulimit_blocks(5121) == 11 and ulimit_blocks(0) == 0
    argv = spawn_argv(["status"], fsize_bytes=1_000_000)
    assert argv[:6] == ["setpriv", "--pdeathsig", "KILL", "--", "/bin/sh", "-c"]
    assert argv[7:] == ["sh", "1954", "git", "status"]
    assert spawn_argv(["x"])[8] == "unlimited"


def test_dash_really_reads_the_limit_as_blocks(tmp_path) -> None:
    """'s unit: ``ulimit -f 10`` lets a 5,120-byte file through and no more (a bytes reading would allow 10)."""
    subprocess.run(
        ["/bin/sh", "-c", "ulimit -f 10; head -c 6000 /dev/zero > out"], cwd=tmp_path, check=False,
        capture_output=True, env={"PATH": "/usr/bin:/bin"},
    )
    assert (tmp_path / "out").stat().st_size == 5120


@needs_setpriv
async def test_the_child_gets_no_core_file_and_the_file_size_limit_through_the_chain(tmp_path) -> None:
    result = await run_git(
        ["/proc/self/limits"], env={"PATH": "/usr/bin:/bin"}, fsize_bytes=1_000_000, git_bin="cat", cwd=tmp_path
    )
    limits = result.stdout.decode()
    core = next(line for line in limits.splitlines() if line.startswith("Max core file size"))
    fsize = next(line for line in limits.splitlines() if line.startswith("Max file size"))
    assert core.split()[-3:-1] == ["0", "0"]
    assert fsize.split()[-3:-1] == [str(1954 * 512)] * 2


@needs_setpriv
async def test_a_write_past_the_limit_dies_of_sigxfsz_and_is_classified_disk(tmp_path) -> None:
    result = await run_git(
        ["-c", "dd if=/dev/zero of=big bs=1k count=64 2>&1"],
        env={"PATH": "/usr/bin:/bin"}, fsize_bytes=10 * 1024, git_bin="sh", cwd=tmp_path,
    )
    assert result.returncode != 0
    assert (tmp_path / "big").stat().st_size == 10 * 1024
    assert classify("fatal: index-pack died of signal 25", 128).kind == "disk"
    assert classify("", -25).kind == "disk"


@needs_setpriv
async def test_stop_kills_the_whole_group_and_a_member_that_left_it(tmp_path) -> None:
    time.monotonic()
    flag = {"stop": False}

    async def raise_flag() -> None:
        await asyncio.sleep(0.4)
        flag["stop"] = True

    asyncio.ensure_future(raise_flag())
    pidfile = tmp_path / "child.pid"
    result = await run_git(
        ["-c", f"set -m; sleep 60 & echo $! > {pidfile}; sleep 60"],
        env={"PATH": "/usr/bin:/bin"}, git_bin="sh", stop=lambda: flag["stop"], tick_s=0.1,
    )
    assert result.stopped
    child = int(pidfile.read_text())
    await asyncio.sleep(0.2)
    assert not Path(f"/proc/{child}").exists() or "Z" in Path(f"/proc/{child}/stat").read_text().split(")")[-1][:3]


@needs_setpriv
async def test_a_fetch_is_killed_when_no_byte_arrives_in_time_and_bytes_received_are_life(tmp_path) -> None:
    """Life is bytes received (``progress_of``): a command whose store grows has its first byte, one whose store never grows
    is killed at ``first_byte_s`` and the kill says which limit ended it."""
    grow = {"n": 0}

    def progress() -> int:
        grow["n"] += 1
        return grow["n"]

    alive = await run_git(
        ["-c", "sleep 1.2"], env={"PATH": "/usr/bin:/bin"}, git_bin="sh", first_byte_s=0.5, tick_s=0.1, progress_of=progress
    )
    assert not alive.stalled and alive.returncode == 0 and alive.first_progress_s is not None
    stalled = await run_git(
        ["-c", "sleep 30"], env={"PATH": "/usr/bin:/bin"}, git_bin="sh", first_byte_s=0.5, tick_s=0.1, progress_of=lambda: 0
    )
    assert stalled.stalled and stalled.stall == "first_byte"


@pytest.fixture
def company_ca(tmp_path, monkeypatch) -> Path:
    """The file of a private CA, named by no variable yet. The combined files made from it stay this test's own."""
    for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "temp").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "temp"))
    monkeypatch.setattr(git_spawn, "_bundles", {})
    ca = tmp_path / "company.pem"
    ca.write_text("-----COMPANY CA-----")
    return ca


def ca_given(repo: Path, ca_file: str | None = None) -> str | None:
    """The CA file a fetch hands git; None when git is left with its own roots."""
    args = fetch_config(repo, "https://github.com/acme/widgets.git", threads=1, ca_file=ca_file)
    return next((a.removeprefix("http.sslCAInfo=") for a in args if a.startswith("http.sslCAInfo=")), None)


def test_a_fetch_trusts_the_certificate_file_the_server_is_set_up_with(tmp_path, monkeypatch, company_ca) -> None:
    """git starts with an empty environment, so ``SSL_CERT_FILE`` and its like reach it only as ``http.sslCAInfo``: without it a
    GitLab behind a private certificate answers the API and refuses every fetch."""
    assert ca_given(tmp_path) is None
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(company_ca))
    assert "-----COMPANY CA-----" in Path(ca_given(tmp_path)).read_text()
    assert ca_given(tmp_path, ca_file="/given.pem") == "/given.pem"
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path))
    assert f"http.sslCAPath={tmp_path}" in fetch_config(tmp_path, "https://gitlab.example.com/acme/web.git", threads=1)
    assert ca_given(tmp_path) is None, "git reads a folder given there as a file"


def test_a_certificate_file_of_the_server_does_not_take_the_public_roots_from_a_fetch(tmp_path, monkeypatch, company_ca) -> None:
    """``SSL_CERT_FILE`` can hold a private CA alone, and git trusts only the file it is given: github.com would be refused."""
    monkeypatch.setenv("SSL_CERT_FILE", str(company_ca))
    first = ca_given(tmp_path)
    content = Path(first).read_text()
    assert "-----COMPANY CA-----" in content and Path(certifi.where()).read_text() in content
    assert ca_given(tmp_path) == first, "written once, not for every fetch"
    before = company_ca.stat()
    company_ca.write_text("-----RENEWED CA-----")
    os.utime(company_ca, ns=(before.st_atime_ns, before.st_mtime_ns))  # as a restored copy keeps its time
    assert "-----RENEWED CA-----" in Path(ca_given(tmp_path)).read_text()


def test_a_certificate_file_that_cannot_be_read_leaves_git_its_own_roots(tmp_path, monkeypatch, company_ca) -> None:
    """Given a path it cannot read, git refuses every host, github.com included."""
    monkeypatch.setenv("SSL_CERT_FILE", str(company_ca.with_name("missing.pem")))
    assert ca_given(tmp_path) is None


def test_without_room_for_a_combined_file_the_private_host_keeps_its_certificate(tmp_path, monkeypatch, company_ca) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(company_ca))

    class FullDisk:
        def __init__(self, fd: int, _mode: str) -> None:
            self.fd = fd

        def __enter__(self) -> "FullDisk":
            return self

        def __exit__(self, *_: object) -> None:
            os.close(self.fd)

        def write(self, _data: bytes) -> int:
            raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as full:
        full.setattr(git_spawn.os, "fdopen", FullDisk)
        assert ca_given(tmp_path) == str(company_ca)
    assert not list((tmp_path / "temp").iterdir()), "the half-written file is removed"
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "no-such-folder"))
    assert ca_given(tmp_path) == str(company_ca)


def test_the_fetch_config_and_env_keep_the_token_off_argv_and_the_url_on_argv_only(tmp_path) -> None:
    url = "https://github.com/acme/widgets.git"
    args = fetch_config(tmp_path, url, threads=3)
    assert f"remote.origin.url={url}" in args
    assert "pack.threads=3" in args and "fetch.unpackLimit=1" in args
    assert not any("bigFileThreshold" in a for a in args), "git's default stays (S1b: no RSS difference)"
    assert "gc.auto=0" in args and "maintenance.auto=false" in args and "http.followRedirects=false" in args
    env = fetch_env(tmp_path, url, "ghp_SECRET")
    assert env["GIT_ALLOW_PROTOCOL"] == "https" and env["GIT_NO_LAZY_FETCH"] == "1"
    assert "ghp_SECRET" not in " ".join(args) and "ghp_SECRET" not in " ".join(spawn_argv(args))
    assert env["GIT_CONFIG_KEY_0"] == f"http.{url}.extraHeader" and env["GIT_CONFIG_COUNT"] == "1"
    assert "ghp_SECRET" not in "".join(v for k, v in env.items() if k != "GIT_CONFIG_VALUE_0")
    assert "GIT_CONFIG_COUNT" not in fetch_env(tmp_path, url, None)


def test_fsck_ignores_only_the_benign_messages_and_leaves_the_dangerous_ones_fatal() -> None:
    args = " ".join(fsck_args())
    for benign in ("badTimezone", "zeroPaddedFilemode"):
        assert f"fetch.fsck.{benign}=ignore" in args
    for fatal in git_spawn.FSCK_FATAL:
        assert fatal.lower() not in args.lower()
    assert classify("error: object 1234: hasDotgit: contains '.git'\nfatal: fsck error in packed object", 128) == (
        GitFailure("fsck", "hasDotgit")
    )


def test_not_our_ref_names_the_sha_and_nothing_else_does() -> None:
    sha = "ab" * 20
    assert not_our_ref_sha(f"fatal: remote error: upload-pack: not our ref {sha}") == sha
    assert not_our_ref_sha("fatal: remote error: upload-pack: not our ref zzz") is None
    assert classify(f"fatal: remote error: upload-pack: not our ref {sha}", 128).kind == "not_our_ref"


def _bare(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", "--bare", str(path)], check=True, env={"PATH": "/usr/bin:/bin"})
    return path


def test_a_read_refuses_a_promisor_repository_and_one_that_names_a_remote(tmp_path) -> None:
    repo = _bare(tmp_path / "ok.git")
    assert_readable(repo)
    promisor = _bare(tmp_path / "p.git")
    (promisor / "objects" / "pack" / "pack-x.promisor").write_text("")
    with pytest.raises(UnsafeRepository):
        assert_readable(promisor)
    partial = _bare(tmp_path / "q.git")
    (partial / "config").write_text("[remote \"origin\"]\n\tpromisor = true\n")
    with pytest.raises(UnsafeRepository):
        assert_readable(partial)
    remote = _bare(tmp_path / "r.git")
    (remote / "config").write_text("[remote \"origin\"]\n\turl = https://example.test/x.git\n")
    with pytest.raises(UnsafeRepository):
        assert_readable(remote)


def test_the_spawn_code_uses_neither_prlimit_nor_preexec_fn_nor_ctypes() -> None:
    for module in (git_spawn, content_fetch, size_budget):
        source = Path(module.__file__).read_text()
        code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith(("#", '"""')))
        assert not re.search(r"preexec_fn\s*=|\bctypes\b|\"prlimit\"|'prlimit'", code), module.__name__


@needs_setpriv
async def test_a_run_reports_the_first_byte_and_the_peak_anonymous_memory(tmp_path) -> None:
    """What the cost model learns from a fetch is measured by the one process runner: the time to the first byte received
    (connect plus the server's enumeration and build) and the peak anonymous memory of the command group."""
    from harness_core.repos.git_cli import git_env

    store = tmp_path / "store"
    store.write_bytes(b"")
    script = tmp_path / "slow-git"
    script.write_text(
        "#!/usr/bin/env python3\nimport time\n"
        f"time.sleep(0.5)\nopen({str(store)!r}, 'ab').write(b'x' * 100)\n"
        "block = bytes([1]) * (80 * 1024 * 1024)\ntime.sleep(0.9)\n"
    )
    script.chmod(0o755)
    result = await run_git(
        ["x"], env=git_env(tmp_path), git_bin=str(script), tick_s=0.05, sample_memory=True, progress_of=lambda: store.stat().st_size
    )
    assert result.returncode == 0
    assert result.first_progress_s is not None and 0.45 <= result.first_progress_s < 3.0
    assert 0 < result.elapsed_s and result.peak_anon_bytes >= 70 * 1024 * 1024, result.peak_anon_bytes
    quiet = await run_git(["x"], env=git_env(tmp_path), git_bin=str(script), tick_s=0.05)
    assert quiet.peak_anon_bytes == 0, "memory is sampled only when asked"


def _script(tmp_path, body: str) -> str:
    path = tmp_path / "fake-git"
    path.write_text("#!/usr/bin/env python3\nimport sys, time, os\n" + body)
    path.chmod(0o755)
    return str(path)


@needs_setpriv
async def test_nothing_git_prints_is_a_sign_of_life(tmp_path) -> None:
    """stderr is the host's text. Flipping percentages, new labels, a flood of lines: none moves the first-byte limit,
    because none is a byte received; a fetch that prints a lot and receives nothing is killed at that limit."""
    from harness_core.repos.git_cli import git_env

    noisy = _script(
        tmp_path,
        "n = 0\nwhile True:\n    n += 1\n"
        "    sys.stderr.write(f'remote: Stage {n}: {n % 100}% ' + 'x' * 4096 + '\\r'); sys.stderr.flush(); time.sleep(0.02)\n",
    )
    time.monotonic()
    result = await run_git(["x"], env=git_env(tmp_path), git_bin=noisy, tick_s=0.05, first_byte_s=0.5, deadline_s=30, progress_of=lambda: 0)
    assert result.stalled and result.stall == "first_byte"  # (a hang is the test timeout's to catch, not a host-clock bound)


@needs_setpriv
async def test_a_host_that_drips_bytes_is_held_no_longer_than_the_deadline(tmp_path) -> None:
    """(drip): a byte every 0.05 s is a first byte and then life for ever; only the deadline bounds it."""
    from harness_core.repos.git_cli import git_env

    store = tmp_path / "store"
    store.write_bytes(b"")
    drip = _script(tmp_path, f"while True:\n    open({str(store)!r}, 'ab').write(b'x'); time.sleep(0.05)\n")
    time.monotonic()
    result = await run_git(
        ["x"], env=git_env(tmp_path), git_bin=drip, tick_s=0.05, first_byte_s=5, deadline_s=1.5, progress_of=lambda: store.stat().st_size
    )
    assert result.stalled and result.stall == "deadline"


@needs_setpriv
async def test_a_silent_phase_after_the_pack_is_in_lives_until_the_deadline_not_the_first_byte_limit(tmp_path) -> None:
    """The connectivity check of a received pack prints nothing and writes nothing and takes as long as the pack is big (under
    a memory limit, minutes): it is allowed by the deadline the expected bytes give, not killed at the first-byte limit."""
    from harness_core.repos.git_cli import git_env

    store = tmp_path / "store"
    store.write_bytes(b"")
    check = _script(tmp_path, f"open({str(store)!r}, 'ab').write(b'x' * 10)\ntime.sleep(2.5)\n")
    result = await run_git(
        ["x"], env=git_env(tmp_path), git_bin=check, tick_s=0.05, first_byte_s=0.5, deadline_s=30, progress_of=lambda: store.stat().st_size
    )
    assert result.returncode == 0 and not result.stalled


@needs_setpriv
async def test_an_honest_enumeration_is_not_killed_while_it_is_inside_its_first_byte_limit(tmp_path) -> None:
    """(honest): a server that enumerates for 3 s before it sends, printing a growing count, is alive at a limit that
    is derived for that size of work; the same host is killed at one derived for a small repository."""
    from harness_core.repos.git_cli import git_env

    store = tmp_path / "store"
    store.write_bytes(b"")
    honest = _script(
        tmp_path,
        "for i in range(30):\n    sys.stderr.write(f'remote: Enumerating objects: {i * 1000}\\r'); sys.stderr.flush(); time.sleep(0.1)\n"
        f"open({str(store)!r}, 'ab').write(b'pack')\n",
    )
    kw = {"env": git_env(tmp_path), "git_bin": honest, "tick_s": 0.05, "progress_of": lambda: store.stat().st_size}
    assert not (await run_git(["x"], first_byte_s=6.0, **kw)).stalled
    store.write_bytes(b"")
    assert (await run_git(["x"], first_byte_s=1.0, **kw)).stall == "first_byte"


@needs_setpriv
async def test_the_first_byte_is_stamped_when_it_arrives_not_at_the_next_tick(tmp_path) -> None:
    """the first-byte history is learned from this stamp; at a coarse tick it was off by up to the tick (live values were
    exactly 1.00 s and 2.00 s). With a 2 s tick and a byte at about 0.3 s, the stamp is far below the tick."""
    from harness_core.repos.git_cli import git_env

    store = tmp_path / "store"
    store.write_bytes(b"")
    script = _script(tmp_path, f"time.sleep(0.3)\nopen({str(store)!r}, 'ab').write(b'x')\ntime.sleep(1.5)\n")
    result = await run_git(
        ["x"], env=git_env(tmp_path), git_bin=script, tick_s=2.0, first_byte_s=20.0, progress_of=lambda: store.stat().st_size
    )
    assert result.first_progress_s is not None and result.first_progress_s < 2.0 / 2, result.first_progress_s


@needs_setpriv
async def test_a_killed_run_reports_the_bytes_it_had_received(tmp_path) -> None:
    """a fetch killed at its deadline is a rate sample: ``progress_bytes`` is the growth of the store."""
    from harness_core.repos.git_cli import git_env

    store = tmp_path / "store"
    store.write_bytes(b"")
    script = _script(tmp_path, f"while True:\n    open({str(store)!r}, 'ab').write(b'x' * 1000); time.sleep(0.05)\n")
    result = await run_git(
        ["x"], env=git_env(tmp_path), git_bin=script, tick_s=0.05, first_byte_s=5, deadline_s=1.0, progress_of=lambda: store.stat().st_size
    )
    assert result.stall == "deadline" and result.progress_bytes >= 5_000



async def _daemon_pid(pidfile: Path) -> int:
    while not (pidfile.is_file() and pidfile.read_text().strip()):  # noqa: ASYNC110 - a file written by another process
        await asyncio.sleep(0.02)
    return int(pidfile.read_text())


def _reap(pid: int) -> None:
    import contextlib
    import os
    import signal

    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGKILL)  # the one process this test started: by pid, never by name


@pytest.mark.parametrize("tail", ["exit 0", "sleep 60"])
async def test_a_daemon_holding_the_pipes_does_not_hold_run_git_and_the_transport_is_closed(tmp_path, monkeypatch, tail: str) -> None:
    """A daemon outside the process tree (its own session, parent gone) keeps the command's pipes open. On Python 3.12
    ``process.wait()`` waits for the pipes, so the run would last as long as the daemon (60 s here). After the command has
    exited, ``run_git`` waits a grace derived from its limits, closes the transport and returns; for a command that is killed
    at its limit the same."""
    pidfile = tmp_path / "daemon.pid"
    processes: list[asyncio.subprocess.Process] = []
    original = asyncio.create_subprocess_exec

    async def recording(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        processes.append(process)
        return process

    monkeypatch.setattr(git_spawn.asyncio, "create_subprocess_exec", recording)
    script = f"(setsid sh -c 'echo $$ > {pidfile}; exec sleep 60' &); {tail}"
    limits = {"first_byte_s": 0.5, "progress_of": lambda: 0} if tail != "exit 0" else {"deadline_s": 0.5}
    try:
        # the daemon lives 60 s: a run_git that waits for its pipes is still running at 20 s
        result = await asyncio.wait_for(
            run_git(["-c", script], env={"PATH": "/usr/bin:/bin"}, git_bin="sh", tick_s=0.05, **limits), 20  # type: ignore[arg-type]
        )
        assert result.stalled == (tail != "exit 0")
        assert processes[0]._transport.is_closing(), "run_git left the transport to its destructor"  # type: ignore[attr-defined]
    finally:
        _reap(await asyncio.wait_for(_daemon_pid(pidfile), 10))


def _spawn_recorded(monkeypatch, *, reaped_first: bool) -> list[asyncio.subprocess.Process]:
    """Records the processes ``run_git`` spawns. ``reaped_first``: the spawn returns only once the exit has been reaped, as
    a loaded host does for a quick command, so the ordering does not depend on timing. On Python 3.12 ``process.wait()``
    then returns at once, even while a daemon still holds the pipes."""
    processes: list[asyncio.subprocess.Process] = []
    original = asyncio.create_subprocess_exec

    async def spawn(*args: object, **kwargs: object) -> asyncio.subprocess.Process:
        process = await original(*args, **kwargs)
        processes.append(process)
        if reaped_first:
            assert await until(lambda: process.returncode is not None)
        return process

    monkeypatch.setattr(git_spawn.asyncio, "create_subprocess_exec", spawn)
    return processes


@needs_setpriv
@pytest.mark.parametrize("reaped_first", [True, False], ids=["reaped_first", "as_spawned"])
async def test_a_clean_exit_whose_pipes_a_daemon_still_holds_is_bounded_and_not_reported_as_success(
    tmp_path, monkeypatch, reaped_first: bool
) -> None:
    """The command exits 0, but a daemon outside its session keeps the pipes open, so what it printed is not known to be
    complete. ``run_git`` returns after its grace instead of waiting for the daemon, and it reports a failed exit: an empty
    stdout must never read as "no refs" or "no objects"."""
    pidfile = tmp_path / "daemon.pid"
    processes = _spawn_recorded(monkeypatch, reaped_first=reaped_first)
    script = f"(setsid sh -c 'echo $$ > {pidfile}; exec sleep 60' &); echo partial; exit 0"
    try:
        # the daemon lives 60 s: a run_git that waits for its pipes is still running at 20 s
        result = await asyncio.wait_for(
            run_git(["-c", script], env={"PATH": "/usr/bin:/bin"}, git_bin="sh", tick_s=0.05, deadline_s=0.5), 20
        )
        assert result.returncode == git_spawn.PIPES_HELD_EXIT
        assert not result.stalled and not result.stopped and result.stall == ""  # not a stall: nothing to learn a limit from
        assert classify(result.stderr, result.returncode).kind == "other"
        assert processes[0]._transport.is_closing(), "run_git left the transport to its destructor"  # type: ignore[attr-defined]
    finally:
        _reap(await asyncio.wait_for(_daemon_pid(pidfile), 10))


@needs_setpriv
@pytest.mark.parametrize("reaped_first", [True, False], ids=["reaped_first", "as_spawned"])
async def test_a_clean_exit_whose_pipes_close_keeps_its_output_and_exit_code(monkeypatch, reaped_first: bool) -> None:
    _spawn_recorded(monkeypatch, reaped_first=reaped_first)
    result = await run_git(
        ["-c", "printf out; printf err >&2; exit 3"], env={"PATH": "/usr/bin:/bin"}, git_bin="sh", tick_s=0.05, deadline_s=5
    )
    assert (result.returncode, result.stdout, result.stderr.strip()) == (3, b"out", "err")
    ok = await run_git(["-c", "printf out"], env={"PATH": "/usr/bin:/bin"}, git_bin="sh", tick_s=0.05, deadline_s=5)
    assert (ok.returncode, ok.stdout, ok.stalled, ok.stopped) == (0, b"out", False, False)


@needs_setpriv
async def test_a_listing_command_whose_pipes_a_daemon_holds_fails_the_listing(tmp_path) -> None:
    """A caller that reads only the exit code (the listing's rev-parse, fsck and walk) fails the listing: it does not take
    the run for a clean one with nothing to say."""
    pidfile = tmp_path / "daemon.pid"
    fake_git = tmp_path / "git"
    fake_git.write_text(f"#!/bin/sh\n(/usr/bin/setsid /bin/sh -c 'echo $$ > {pidfile}; exec /bin/sleep 60' &)\nexit 0\n")
    fake_git.chmod(0o700)
    listing = ListingRepo(tmp_path / "cache", runner=None, git_bin=str(fake_git))  # type: ignore[arg-type]
    try:
        with pytest.raises(ListingError):
            await asyncio.wait_for(listing._run_git(tmp_path / "work", "rev-parse", "--verify", "HEAD^{tree}"), 20)
    finally:
        _reap(await asyncio.wait_for(_daemon_pid(pidfile), 10))


@needs_setpriv
@pytest.mark.timeout(120)  # two rev-list attempts, each held for its default grace twice: about 20 s
async def test_a_reachability_list_whose_pipes_a_daemon_holds_writes_and_deletes_no_pack(tmp_path) -> None:
    """Compaction pipes ``rev-list``'s stdout into ``pack-objects``, then writes the new pack as a promisor and deletes every
    other pack. A ``rev-list`` that exited 0 while a daemon still held its pipes gave an empty list that read as complete;
    the copy's packs must stay as they were and the listing must fail."""
    pids = tmp_path / "daemon.pids"
    fake_git = tmp_path / "git"
    fake_git.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f"  *rev-list*) (/usr/bin/setsid /bin/sh -c 'echo $$ >> {pids}; exec /bin/sleep 60' &); exit 0 ;;\n"
        "  *pack-objects*) /bin/cat > /dev/null; echo 0123456789abcdef0123456789abcdef01234567; exit 0 ;;\n"
        "esac\n"
        "exit 1\n"
    )
    fake_git.chmod(0o700)
    work = tmp_path / "work"
    pack_dir = work / "objects" / "pack"
    pack_dir.mkdir(parents=True)
    for name in ("a", "b", "c"):  # three packs of no objects: more than the copy warrants, so compaction runs
        (pack_dir / f"pack-{name}.idx").write_bytes(b"\0" * 1072)
        (pack_dir / f"pack-{name}.pack").write_bytes(b"PACK")
    before = sorted(entry.name for entry in pack_dir.iterdir())
    listing = ListingRepo(tmp_path / "cache", runner=None, git_bin=str(fake_git))  # type: ignore[arg-type]
    try:
        with pytest.raises(ListingError):
            await asyncio.wait_for(listing._compact(work, "f" * 40, None), 90)
        assert sorted(entry.name for entry in pack_dir.iterdir()) == before
    finally:
        assert await until(lambda: pids.is_file() and pids.read_text().strip() != "")
        for pid in pids.read_text().split():
            _reap(int(pid))
