"""``ContentCache.admit_staged``: packs of a staging repository move into the non-promisor ``content.git`` with a ``.members`` manifest.
Real git, no network."""
from __future__ import annotations

# ruff: noqa: ANN202, TC003
import json
import os
import subprocess
from pathlib import Path

import pytest

from app.connectors.core.base.content_cache import content_fetch
from app.connectors.core.base.content_cache.content_fetch import ContentCache
from app.connectors.core.base.content_cache.types import RepoKey

pytestmark = pytest.mark.anyio
ENV = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "HOME": "/nonexistent"}


def _git(*args: str, stdin: bytes | None = None, cwd: Path | None = None) -> str:
    return subprocess.run(["git", *args], check=True, env=ENV, input=stdin, capture_output=True, cwd=cwd).stdout.decode().strip()


def _staged(tmp: Path, name: str, *payloads: bytes) -> tuple[Path, list[str]]:
    """A bare staging repository with one pack holding the payloads' blobs."""
    stage = tmp / name
    _git("init", "-q", "--bare", str(stage))
    shas = []
    for i, data in enumerate(payloads):
        src = tmp / f"{name}.{i}.src"
        src.write_bytes(data)
        shas.append(_git(f"--git-dir={stage}", "hash-object", "-w", str(src)))
    _git(f"--git-dir={stage}", "pack-objects", "-q", str(stage / "objects" / "pack" / "pack"), stdin=("\n".join(shas) + "\n").encode())
    for d in (stage / "objects").iterdir():
        if len(d.name) == 2:
            for f in d.iterdir():
                f.unlink()
            d.rmdir()
    return stage, shas


async def _no_remote(_key):
    raise AssertionError("no fetch")


async def test_a_crash_between_the_pack_and_its_index_leaves_content_consistent(tmp_path, monkeypatch) -> None:
    cache = ContentCache(tmp_path / "cache", _no_remote)
    key = RepoKey("o", "c", "1")
    stage, [sha] = _staged(tmp_path, "s1", b"payload one\n" * 100)
    real = os.replace

    def crash(src, dst):
        if str(dst).endswith(".idx"):
            raise KeyboardInterrupt("killed mid-admit")
        return real(src, dst)

    monkeypatch.setattr(content_fetch.os, "replace", crash)
    with pytest.raises(KeyboardInterrupt):
        await cache.admit_staged(key, stage)
    monkeypatch.setattr(content_fetch.os, "replace", real)
    pack_dir = cache.content_dir(key) / "objects" / "pack"
    assert await cache.present_sizes(key, [sha]) == {}, "a pack without its index is claimed present"
    stage2, [sha2] = _staged(tmp_path, "s2", b"payload one\n" * 100)
    arrived, _, _ = await cache.admit_staged(key, stage2)
    assert sha2 == sha and sha in arrived
    assert await cache.read_blob(key, sha) == b"payload one\n" * 100
    assert not [n for n in os.listdir(pack_dir) if n.endswith(".pack") and not (pack_dir / (n[:-5] + ".idx")).exists()]


async def test_a_skipped_pack_is_not_admitted(tmp_path) -> None:
    """The tip's tree-only pack is in the staging repository too; admitting it would put trees and commits of no use in ``content.git``."""
    cache = ContentCache(tmp_path / "cache", _no_remote)
    key = RepoKey("o", "c", "1")
    stage, [first] = _staged(tmp_path, "s", b"the tip's pack\n" * 50)
    skip = {n[: -len(".idx")] for n in os.listdir(stage / "objects" / "pack") if n.endswith(".idx")}
    src = tmp_path / "second.src"
    src.write_bytes(b"the head's blob\n" * 50)
    second = _git(f"--git-dir={stage}", "hash-object", "-w", str(src))
    _git(f"--git-dir={stage}", "pack-objects", "-q", str(stage / "objects" / "pack" / "pack"), stdin=f"{second}\n".encode())
    for d in (stage / "objects").iterdir():
        if len(d.name) == 2:
            for f in d.iterdir():
                f.unlink()
            d.rmdir()
    arrived, _, _ = await cache.admit_staged(key, stage, skip_packs=skip)
    assert second in arrived and first not in arrived
    assert await cache.present_sizes(key, [first, second]) == {second: len(b"the head's blob\n" * 50)}


async def test_the_manifest_names_what_each_pack_served(tmp_path) -> None:
    """``.members`` is what a later run reads to decide a pack may go: the blob ids it was fetched for (empty members make a pack look
    settled at once)."""
    cache = ContentCache(tmp_path / "cache", _no_remote)
    key = RepoKey("o", "c", "1")
    stage, [a, b] = _staged(tmp_path, "s", b"aaa\n" * 40, b"bbb\n" * 40)
    await cache.admit_staged(key, stage, members={a: [a]})
    [pack] = cache.pack_members(key)
    assert pack.record_ids == (a,)
    manifest = next((cache.content_dir(key) / "objects" / "pack").glob("*.members"))
    assert json.loads(manifest.read_text())["members"] == {a: [a]}
    await cache.evict_packs(key, [pack.pack])
    assert cache.pack_members(key) == [] and await cache.present_sizes(key, [a, b]) == {}


async def test_admit_names_the_hash_for_a_git_that_crashes_without_it(tmp_path) -> None:
    """git 2.47 (the image's Debian 13 git) segfaults in ``show-index`` outside a repository when no hash is given: every pack was
    refused and no file was ever served from git. This git does the same, so the test fails wherever the hash is left out."""
    shim = tmp_path / "git-247"
    shim.write_text(
        '#!/bin/sh\n'
        'for a in "$@"; do case "$a" in --git-dir=*|--object-format=*) exec git "$@";; esac; done\n'
        'for a in "$@"; do [ "$a" = show-index ] && kill -SEGV $$; done\n'
        'exec git "$@"\n'
    )
    shim.chmod(0o755)
    cache = ContentCache(tmp_path / "cache", _no_remote, git_bin=str(shim))
    stage, [sha] = _staged(tmp_path, "s", b"served from git\n" * 30)
    arrived, moved, _ = await cache.admit_staged(RepoKey("o", "c", "1"), stage)
    assert sha in arrived and len(moved) == 1
