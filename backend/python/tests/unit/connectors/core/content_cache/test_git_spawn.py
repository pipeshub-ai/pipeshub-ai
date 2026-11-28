"""The spawn chain and hostile-repository settings of the content fetch (TG-40, TG-39, TG-50, TG-51, TG-55, TG-9)."""

import asyncio
import re
import subprocess
import time
from pathlib import Path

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
from harness_core.repos.git_cli import GitFailure
from harness_core.repos.git_cli import classify_failure as classify
from tests.support.setpriv import needs_setpriv


def test_ulimit_is_counted_in_512_byte_blocks() -> None:
    assert ulimit_blocks(5120) == 10 and ulimit_blocks(5121) == 11 and ulimit_blocks(0) == 0
    argv = spawn_argv(["status"], fsize_bytes=1_000_000)
    assert argv[:6] == ["setpriv", "--pdeathsig", "KILL", "--", "/bin/sh", "-c"]
    assert argv[7:] == ["sh", "1954", "git", "status"]
    assert spawn_argv(["x"])[8] == "unlimited"


def test_dash_really_reads_the_limit_as_blocks(tmp_path) -> None:
    """TG-40's unit: ``ulimit -f 10`` lets a 5,120-byte file through and no more (a bytes reading would allow 10)."""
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
    started = time.monotonic()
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
    assert result.stopped and time.monotonic() - started < 10
    child = int(pidfile.read_text())
    await asyncio.sleep(0.2)
    assert not Path(f"/proc/{child}").exists() or "Z" in Path(f"/proc/{child}/stat").read_text().split(")")[-1][:3]


@needs_setpriv
async def test_silence_kills_a_stalled_fetch_but_growth_is_a_sign_of_life(tmp_path) -> None:
    grow = {"n": 0}

    def progress() -> int:
        grow["n"] += 1
        return grow["n"]

    alive = await run_git(
        ["-c", "sleep 1.2"], env={"PATH": "/usr/bin:/bin"}, git_bin="sh", silence_s=0.5, tick_s=0.1, progress_of=progress
    )
    assert not alive.stalled and alive.returncode == 0
    stalled = await run_git(
        ["-c", "sleep 30"], env={"PATH": "/usr/bin:/bin"}, git_bin="sh", silence_s=0.5, tick_s=0.1, progress_of=lambda: 0
    )
    assert stalled.stalled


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
async def test_a_run_reports_the_first_sign_of_life_the_gap_between_signs_and_the_peak_anonymous_memory(tmp_path) -> None:
    """What the cost model learns from a fetch is measured by the one process runner: time to the first sign of life
    (connect plus the server's build), the p99 gap between signs, and the peak anonymous memory of the command group."""
    from harness_core.repos.git_cli import git_env

    script = tmp_path / "slow-git"
    script.write_text(
        "#!/usr/bin/env python3\nimport sys, time\n"
        "time.sleep(0.5)\nsys.stderr.write('Receiving objects: 10%\\r'); sys.stderr.flush()\n"
        "time.sleep(0.3)\nblock = bytes([1]) * (80 * 1024 * 1024)\n"
        "time.sleep(0.6)\nsys.stderr.write('Receiving objects: 90%\\r'); sys.stderr.flush()\n"
    )
    script.chmod(0o755)
    result = await run_git(["x"], env=git_env(tmp_path), git_bin=str(script), tick_s=0.05, sample_memory=True)
    assert result.returncode == 0
    assert result.first_progress_s is not None and 0.45 <= result.first_progress_s < 3.0
    assert result.gap_p99_s >= 0.55, "the longest silence between two signs is the second gap"
    assert 0 < result.elapsed_s and result.peak_anon_bytes >= 70 * 1024 * 1024, result.peak_anon_bytes
    quiet = await run_git(["x"], env=git_env(tmp_path), git_bin=str(script), tick_s=0.05)
    assert quiet.peak_anon_bytes == 0, "memory is sampled only when asked"


@needs_setpriv
async def test_a_command_that_prints_nothing_and_writes_no_file_but_keeps_reading_is_alive(tmp_path) -> None:
    """The silent phases of a fetch (the connectivity check of a received pack) are told from a hung command by the
    group's I/O: a stall limit shorter than the command's run does not kill it while it works."""
    from harness_core.repos.git_cli import git_env

    data = tmp_path / "data"
    data.write_bytes(bytes(64 * 1024 * 1024))
    busy = tmp_path / "busy-git"
    busy.write_text(
        "#!/usr/bin/env python3\nimport sys, time\nend = time.monotonic() + 2.5\n"
        f"while time.monotonic() < end:\n    open({str(data)!r}, 'rb').read(8 * 1024 * 1024)\n    time.sleep(0.05)\n"
    )
    busy.chmod(0o755)
    hung = tmp_path / "hung-git"
    hung.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(30)\n")
    hung.chmod(0o755)
    alive = await run_git(["x"], env=git_env(tmp_path), git_bin=str(busy), tick_s=0.05, silence_s=1.0, progress_of=lambda: 0, weak_life_s=30.0)
    assert alive.returncode == 0 and not alive.stalled, "a command doing I/O was killed as silent"
    dead = await run_git(["x"], env=git_env(tmp_path), git_bin=str(hung), tick_s=0.05, silence_s=1.0, progress_of=lambda: 0, weak_life_s=30.0)
    assert dead.stalled, "a command that does nothing is not killed"


@needs_setpriv
async def test_a_build_whose_percentage_moves_is_alive_and_one_that_repeats_itself_is_not(tmp_path) -> None:
    """The server's ``Compressing objects: 45%`` lines are progress of the work (a build of a large pack sends nothing
    else for minutes); the same line, or a line without a percentage, repeated for ever is not."""
    from harness_core.repos.git_cli import git_env

    def script(name: str, body: str) -> str:
        path = tmp_path / name
        path.write_text("#!/usr/bin/env python3\nimport sys, time\n" + body)
        path.chmod(0o755)
        return str(path)

    moving = script(
        "moving-git",
        "for i in range(1, 31):\n    sys.stderr.write(f'remote: Compressing objects: {i:3d}% ({i}/30)\\r'); sys.stderr.flush(); time.sleep(0.1)\n",
    )
    stuck = script(
        "stuck-git",
        "for i in range(300):\n    sys.stderr.write('remote: Compressing objects:  45% (3/7)\\r'); sys.stderr.flush(); time.sleep(0.1)\n",
    )
    kw = {"env": git_env(tmp_path), "tick_s": 0.05, "silence_s": 5.0, "progress_of": lambda: 0, "weak_life_s": 1.0}
    alive = await run_git(["x"], git_bin=moving, **kw)
    assert alive.returncode == 0 and not alive.stalled, "a build whose percentage moved was killed"
    dead = await run_git(["x"], git_bin=stuck, **kw)
    assert dead.stalled, "a line repeating one percentage kept the fetch alive"


@needs_setpriv
async def test_a_silent_phase_that_reads_megabytes_is_progress_but_a_byte_trickle_is_not(tmp_path) -> None:
    """The connectivity check of a received pack prints nothing, changes no file and takes as long as the pack is big (under
    a memory limit, minutes): its I/O volume is the progress. A few bytes a second is a sign of life, not progress."""
    from harness_core.repos.git_cli import git_env

    data = tmp_path / "data"
    data.write_bytes(bytes(32 * 1024 * 1024))
    reader = tmp_path / "reader-git"
    reader.write_text(f"#!/usr/bin/env python3\nimport time\nend = time.monotonic() + 4\nwhile time.monotonic() < end:\n    open({str(data)!r}, 'rb').read(4 * 1024 * 1024)\n    time.sleep(0.1)\n")
    reader.chmod(0o755)
    trickle = tmp_path / "trickle-git"
    trickle.write_text(f"#!/usr/bin/env python3\nimport time\nend = time.monotonic() + 30\nwhile time.monotonic() < end:\n    open({str(data)!r}, 'rb').read(16)\n    time.sleep(0.1)\n")
    trickle.chmod(0o755)
    kw = {"env": git_env(tmp_path), "tick_s": 0.05, "silence_s": 5.0, "progress_of": lambda: 0, "weak_life_s": 1.0}
    assert not (await run_git(["x"], git_bin=str(reader), **kw)).stalled
    assert (await run_git(["x"], git_bin=str(trickle), **kw)).stalled
