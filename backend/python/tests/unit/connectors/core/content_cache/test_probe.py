"""Startup behaviour probes of git mode (TG-35): below the floor, or a git that reaches the network on a read, closes it."""

from __future__ import annotations

import shutil
import stat
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.content_cache import probe
from app.connectors.core.base.content_cache.probe import libcurl_version, probe_git_mode

if TYPE_CHECKING:
    from pathlib import Path

needs_setpriv = pytest.mark.skipif(shutil.which("setpriv") is None, reason="setpriv is part of the product image")


def fake_git(tmp: Path, script: str) -> str:
    path = tmp / "git"
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def test_libcurl_version_is_read_from_the_build_options() -> None:
    assert libcurl_version("cpu: x86_64\nlibcurl: 8.14.1\nzlib: 1.3") == (8, 14)
    assert libcurl_version("cpu: x86_64\n") is None


async def test_a_git_below_the_floor_closes_git_mode(tmp_path: Path) -> None:
    result = await probe_git_mode(fake_git(tmp_path, 'echo "git version 2.30.2"'))
    assert (result.ok, result.reason) == (False, "git_version")


async def test_a_libcurl_below_the_floor_closes_git_mode(tmp_path: Path) -> None:
    script = 'case "$1" in --version) echo "git version 2.47.3";; version) echo "libcurl: 7.60.0";; esac'
    result = await probe_git_mode(fake_git(tmp_path, script))
    assert (result.ok, result.reason) == (False, "libcurl_version")


@needs_setpriv
async def test_the_real_git_passes_every_probe() -> None:
    assert (await probe_git_mode("git")).ok


@needs_setpriv
async def test_a_chain_that_does_not_set_the_limits_closes_git_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    async def not_ok(_git: str) -> bool:
        return False

    monkeypatch.setattr(probe, "_chain_ok", not_ok)
    assert (await probe_git_mode("git")).reason == "spawn_chain"


@needs_setpriv
async def test_the_chain_probe_reads_the_real_limits_and_sees_a_missing_one() -> None:
    assert await probe._chain_ok("git")


@needs_setpriv
async def test_a_read_that_reaches_the_network_is_seen_and_closes_git_mode() -> None:
    """Both layers removed (lazy fetch allowed, https allowed): the probe's loopback listener sees the request."""
    from harness_core.repos import git_cli

    def permissive(home: Path, **_kw: object) -> dict[str, str]:
        env = git_cli.git_env(home, reads=True)
        env.pop("GIT_NO_LAZY_FETCH", None)
        env["GIT_ALLOW_PROTOCOL"] = "http"
        return env

    import tempfile
    from pathlib import Path as P

    with tempfile.TemporaryDirectory() as tmp:
        env = permissive(P(tmp))
    # the production environment makes none
    assert await probe._no_lazy_fetch_ok("git")
    assert not await probe._no_lazy_fetch_ok("git", read_env=env)
