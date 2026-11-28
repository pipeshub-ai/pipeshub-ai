"""S8a TG-58 (Spike 1b gate): a pack bigger than the container's memory is fetched with no OOM kill.

A Chromium-shaped fetch (many incompressible blobs, one chunk, a pack of about 1 GB) runs in a cgroup whose ``memory.max`` is a
fraction of the pack. The pack's file-backed pages must be reclaimed, the fetch must complete, nothing may be OOM-killed, and the
anonymous memory of git and its children, summed, must stay under what the memory ledger priced for the chunk.

Needs cgroup v2 with the memory controller delegated to the user (``systemd-run --user --scope -p MemoryMax=...`` works). Where
it is missing the test skips with the reason, unless ``PIPESHUB_REQUIRE_CGROUP=1`` (the workflow sets it), when it fails.
Size: ``PIPESHUB_TG58_PACK_MB`` (default 1100) and ``PIPESHUB_TG58_MEMORY_MAX_MB`` (default 300).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import ssl
import subprocess
import sys
from pathlib import Path

import pytest

from app.connectors.core.base.content_cache.size_budget import BootstrapRss
from tests.support.git_host import (
    GitHttpHost,
    bare_repository,
    git,
    https_pki,
    working_copy,
)

PACK_MB = int(os.environ.get("PIPESHUB_TG58_PACK_MB", "1100"))
# The limit grows with the pack (seeding, pushing and serving it all scale with its size; a loaded runner takes minutes
# per 100 MB), and can be set outright.
TIMEOUT_S = int(os.environ.get("PIPESHUB_TG58_TIMEOUT_S", str(600 + PACK_MB * 6)))
pytestmark = [pytest.mark.slow, pytest.mark.timeout(TIMEOUT_S)]

MEMORY_MAX_MB = int(os.environ.get("PIPESHUB_TG58_MEMORY_MAX_MB", "300"))
BLOB = 256 * 1024
WORKER = Path(__file__).with_name("_git_fetch_worker.py")


def scope_command() -> list[str]:
    """``systemd-run`` in a user's session, or the system's when running as root (a CI runner runs this under sudo)."""
    return ["systemd-run", "--scope", "-q"] if os.geteuid() == 0 else ["systemd-run", "--user", "--scope", "-q"]


def cgroup_unavailable() -> str | None:
    if shutil.which("systemd-run") is None:
        return "systemd-run is not installed"
    probe = subprocess.run([*scope_command(), "-p", "MemoryMax=64M", "true"], capture_output=True, text=True, check=False)
    return None if probe.returncode == 0 else f"cgroup memory limits are not delegated to the user: {probe.stderr.strip()[:200]}"


def sha_of(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()


async def test_a_pack_larger_than_memory_max_is_fetched_without_an_oom_kill(tmp_path: Path) -> None:
    why = cgroup_unavailable()
    if why is not None:
        if os.environ.get("PIPESHUB_REQUIRE_CGROUP") == "1":
            pytest.fail(why)
        pytest.skip(why)
    count = PACK_MB * 1024 * 1024 // BLOB
    seed = working_copy(tmp_path / "seed")
    shas: list[str] = []
    for i in range(count):
        data = os.urandom(BLOB)
        folder = seed / f"d{i % 64}"
        folder.mkdir(exist_ok=True)
        (folder / f"f{i}.bin").write_bytes(data)
        shas.append(sha_of(data))
    pack_config = ("-c", "core.compression=0", "-c", "core.looseCompression=0", "-c", "pack.compression=0")
    git(*pack_config, "add", "-A", cwd=seed)
    git(*pack_config, "commit", "-q", "-m", "all", cwd=seed)
    bare = bare_repository(tmp_path / "srv", "acme/widgets", seed)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=bare)
    shutil.rmtree(seed)
    ca, cert, key = https_pki(["localhost"])
    for name, text in (("ca", ca), ("cert", cert), ("key", key)):
        (tmp_path / f"{name}.pem").write_text(text)
    tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    tls.load_cert_chain(str(tmp_path / "cert.pem"), str(tmp_path / "key.pem"))
    host = GitHttpHost(tmp_path / "srv")
    await host.start("127.0.0.1", tls=tls)
    (tmp_path / "shas").write_text("\n".join(shas))
    result_file = tmp_path / "result.json"
    try:
        proc = await asyncio.create_subprocess_exec(
            *scope_command(), "-p", f"MemoryMax={MEMORY_MAX_MB}M", "-p", "MemorySwapMax=0",
            sys.executable, str(WORKER), f"https://localhost:{host.port}/acme/widgets.git", str(tmp_path / "ca.pem"),
            str(tmp_path / "cache"), str(tmp_path / "shas"), str(result_file),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        assert proc.returncode == 0, out.decode()[-2000:]
    finally:
        await host.stop()
    got = json.loads(result_file.read_text())
    limit = MEMORY_MAX_MB * 1024 * 1024
    assert got["failure"] is None and got["fetched"] == count and got["missing"] == 0, json.dumps(got)
    assert got["received"] > 2 * limit, f"the control: the pack ({got['received']} bytes) must exceed memory.max ({limit}) to prove reclaim"
    assert got["events"].get("oom_kill", 0) == 0 and got["events"].get("oom", 0) == 0, got["events"]
    assert got["events"].get("max", 0) > 0, "the limit was never reached: the test did not exercise reclaim"
    priced = BootstrapRss().expected(count, BLOB)
    assert got["git_anon_peak_bytes"] <= priced, f"git held {got['git_anon_peak_bytes']} bytes of anonymous memory, the ledger priced {priced}"
