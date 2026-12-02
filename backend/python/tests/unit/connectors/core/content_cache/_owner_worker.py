"""Helper process of the lifecycle tests (run as a script, never collected).

``spawn <dir> <pdeathsig:0|1>``: starts ``sleep`` in its own session (with or without the setpriv chain), records the
owner file in <dir>, prints ``READY <pgid>`` and waits to be killed.
``watch <shared> <org> <connector>``: a replica: spawns ``sleep``, runs a Watchdog over the shared dir with the
app status read from <shared>/status, prints ``READY <pgid>`` and then ``STOPPED <reason>``.
"""

from __future__ import annotations

import asyncio
import os
import sys
import time
from pathlib import Path

from app.connectors.core.base.content_cache import layout
from app.connectors.core.base.content_cache.lifecycle import (
    FetchRegistry,
    Watchdog,
    kill_own_group,
    spawn_owned,
)
from app.connectors.core.base.content_cache.owner import write_owner
from app.connectors.core.base.content_cache.tombstone import Tombstones
from app.connectors.core.base.content_cache.types import RepoKey


async def spawn(directory: Path, pdeathsig: bool) -> None:
    owner_path = layout.owner_file(directory)
    if pdeathsig:
        _, owner = await spawn_owned(
            ["sleep", "600"], env={"PATH": "/usr/bin:/bin"}, cwd=directory, budget_bytes=1 << 20, owner_path=owner_path
        )
    else:
        proc = await asyncio.create_subprocess_exec("sleep", "600", cwd=directory, start_new_session=True)
        from app.connectors.core.base.content_cache.owner import new_owner

        owner = new_owner(pgid=proc.pid)
        write_owner(owner_path, owner)
    print(f"READY {owner.pgid}", flush=True)
    time.sleep(600)


async def watch(shared: Path, org: str, connector: str) -> None:
    key = RepoKey(org, connector, "r1")
    workdir = shared / "w"
    workdir.mkdir(parents=True, exist_ok=True)
    owner_path = layout.owner_file(workdir)
    proc, owner = await spawn_owned(
        ["sleep", "600"], env={"PATH": "/usr/bin:/bin"}, cwd=workdir, budget_bytes=1 << 20, owner_path=owner_path
    )

    async def status() -> str | None:
        text = (shared / "status").read_text().strip()
        return None if text == "GONE" else text

    registry = FetchRegistry()
    stop = registry.register(key, os.getpid(), proc.pid)
    dog = Watchdog(key, owner, stop, Tombstones(shared / "cache"), status, kill_own_group(proc.pid),
                   owner_path=owner_path, status_every=int(os.environ.get("STATUS_EVERY", "5")))  # fmt: skip
    print(f"READY {proc.pid}", flush=True)
    reason = await dog.run(tick_s=0.05)
    await proc.wait()
    print(f"STOPPED {reason.value if reason else None} status_reads={dog.status_reads}", flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "spawn":
        asyncio.run(spawn(Path(sys.argv[2]), sys.argv[3] == "1"))
    else:
        asyncio.run(watch(Path(sys.argv[2]), sys.argv[3], sys.argv[4]))
