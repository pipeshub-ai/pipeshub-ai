"""Copy this install's graph into PostgreSQL. From ``backend/python``:

    python -m app.migrations.graph_to_pg preflight [--accept FILE]
    python -m app.migrations.graph_to_pg bulk --offline [--workers N] [--accept FILE]
    python -m app.migrations.graph_to_pg verify [--sample N] [--accept FILE]
    python -m app.migrations.graph_to_pg status
    python -m app.migrations.graph_to_pg reset --yes

The source is the store ``DATA_STORE`` names (the one the install runs on now), read with the install's graph settings. The copy is
written with the connectors login (``PG_CORE_URL``); its state and ``ANALYZE`` use the migrate login (``PG_MIGRATE_URL``). ``bulk --offline``
needs the source in read-only mode first, and ``verify`` checks it still is. ``--accept FILE`` is a JSON list of row names a report printed,
reviewed and accepted as not copied exactly.

The report is JSON on stdout, one event per line on stderr. Exit codes: 0 done, 1 failed, 2 usage, 3 the copy is not exact.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from typing import TYPE_CHECKING, Any

from app.migrations.graph_to_pg.stage import USAGE, GraphStage, Stores

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

# Per command: flag -> whether it takes a value. Anything else is a usage error, before any connection is opened.
FLAGS: dict[str, dict[str, bool]] = {
    "preflight": {"--accept": True},
    "bulk": {"--offline": False, "--online": False, "--workers": True, "--stop-after-batches": True, "--accept": True},
    "verify": {"--sample": True, "--accept": True},
    "status": {},
    "reset": {"--yes": False},
}
_INTS = ("--workers", "--stop-after-batches", "--sample")


class Usage(ValueError):
    pass


def parse(argv: Sequence[str]) -> tuple[str, dict[str, Any]]:
    if not argv or argv[0] not in FLAGS:
        raise Usage(f"a command is required: {', '.join(FLAGS)}")
    cmd, allowed, flags, rest = argv[0], FLAGS[argv[0]], {}, list(argv[1:])
    while rest:
        f = rest.pop(0)
        if f not in allowed:
            raise Usage(f"{cmd} does not take {f}")
        if f in flags:
            raise Usage(f"{f} is given twice")
        if allowed[f]:
            if not rest or rest[0].startswith("--"):
                raise Usage(f"{f} needs a value")
            v = rest.pop(0)
            if f in _INTS and (not v.isdigit() or int(v) < 1):
                raise Usage(f"{f} takes a whole number of at least 1")
            flags[f] = int(v) if f in _INTS else v
        else:
            flags[f] = True
    if cmd == "bulk" and "--online" in flags:
        raise Usage("bulk --online needs the change feed, which this version does not have; copy with --offline")
    if cmd == "bulk" and "--offline" not in flags:
        raise Usage("bulk needs --offline")
    if cmd == "reset" and "--yes" not in flags:
        raise Usage("reset ends the running copy's job; say --yes")
    return cmd, flags


def read_accept(path: str | None) -> frozenset[str]:
    if path is None:
        return frozenset()
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)
    if not isinstance(rows, list) or not all(isinstance(r, str) for r in rows):
        raise Usage("--accept takes a JSON list of row names")
    return frozenset(rows)


#: DATA_STORE -> builder of (reader, provider) of that store.
SOURCES: dict[str, Callable[[logging.Logger], Awaitable[tuple[Any, Any]]]] = {}      # each store's reader registers here


async def deployment(logger: logging.Logger) -> Stores:
    from app.core.db import DbConfig, KernelDB
    from app.migrations.graph_to_pg.checkpoints import CheckpointStore
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    store = os.environ.get("DATA_STORE", "arangodb")
    if store not in SOURCES:
        raise Usage(f"DATA_STORE={store!r}: the copy reads from one of {sorted(SOURCES)}")
    reader, source = await SOURCES[store](logger)
    db = KernelDB(DbConfig.from_env("connectors"))
    await db.start()
    return Stores(reader, source, PostgresGraphProvider(logger, db), db, CheckpointStore(os.environ["PG_MIGRATE_URL"]), close=source.http_client.disconnect)


def _emit(event: dict[str, Any]) -> None:
    sys.stderr.write(json.dumps(event) + "\n")


async def main(argv: Sequence[str], build: Callable[[logging.Logger], Awaitable[Stores]] = deployment) -> int:
    try:
        cmd, flags = parse(argv)
        accept = read_accept(flags.get("--accept"))
    except (Usage, OSError, json.JSONDecodeError) as e:
        sys.stderr.write(f"graph_to_pg: {e}\n{__doc__}")
        return USAGE
    stores = await build(logging.getLogger("graph_to_pg"))
    stage = GraphStage(stores, _emit)
    try:
        if cmd == "preflight":
            code, report, _ = await stage.preflight(accept)
        elif cmd == "bulk":
            code, report = await stage.bulk(workers=flags.get("--workers", 4), stop_after=flags.get("--stop-after-batches"), accept=accept)
        elif cmd == "verify":
            code, report = await stage.verify(sample=flags.get("--sample", 0), accept=accept)
        elif cmd == "status":
            code, report = await stage.status()
        else:
            code, report = await stage.reset()
    finally:
        await stores.jobs.close()
        await stores.db.close()
        if stores.close is not None:
            await stores.close()
    sys.stdout.write(json.dumps(report, sort_keys=True, default=str) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))

