"""Copy this install's graph into PostgreSQL. From ``backend/python``:

    python -m app.migrations.graph_to_pg fill-source
    python -m app.migrations.graph_to_pg preflight [--accept FILE]
    python -m app.migrations.graph_to_pg bulk --offline [--workers N] [--accept FILE]
    python -m app.migrations.graph_to_pg verify [--sample N [--seed S]] [--accept FILE]
    python -m app.migrations.graph_to_pg status
    python -m app.migrations.graph_to_pg reset --yes
    python -m app.migrations.graph_to_pg reset --wipe-target --confirm ORG_ID

Order when the documents move from MongoDB too: the documents first (``deployment/docker-compose/scripts/migrate-to-postgres.sh``),
then the graph. The copy goes into the org PostgreSQL holds; preflight reports ``identity_org`` while it holds none.

``preflight`` changes nothing, so run it while the application still runs: it also reads every node and names those PostgreSQL would refuse
(``refused_node``), at most 20 for one reason; a reason with more cannot be accepted there. Left out of the copy on purpose, and so equal in
``verify``: a connector's ``roleCarrier...`` fields, which are derived from the person edges, and what an old knowledge base's app kept of the
record group it was. A field of those that closes or hides something is not left out: its app is refused.

After the copy, switch ``DATA_STORE`` to ``postgres`` (Docker Compose; the Helm chart always sets ``DATA_STORE`` to Neo4j or
ArangoDB, so it cannot run on the copy). The app records which stores an install runs on: where that record already names
the old graph store, that first start stops and prints a code; set ``PIPESHUB_STORES_CHANGE`` to it in ``.env`` and start again.

The source is the store ``DATA_STORE`` names (the one the install runs on now), read with the install's graph settings. The copy is
written with the connectors login (``PG_CORE_URL``), the install's org is read with the jobs login (``PG_JOBS_URL``), and the copy's state
and ``ANALYZE`` use the migrate login (``PG_MIGRATE_URL``), which must be a direct address, not a transaction pooler: one copy process
runs at a time under a session lock, and a pooled connection is refused.

``fill-source`` runs the source's own backfill of fields one collection keeps in step with another; run it while the source still takes
writes, when preflight reports ``derived_fields_pending``. ``bulk --offline`` needs the source in read-only mode first, and ``verify``
checks it still is and has not restarted. ``--accept FILE`` is a JSON list of entries a report printed (``{"row", "diff", "digest"}``),
each a difference reviewed (``refused_because`` and ``instead`` beside them are ignored) and accepted as not copied exactly; an entry covers that difference at that digest only.
A missing row the access check reads is never accepted (an edge of ``authenticatedAs``, ``belongsTo``, ``inheritPermissions``, ``nodeRelations`` or
``permission``; a node of ``groups``, ``recordGroups``, ``roles``, ``sourceAccounts`` or ``teams``): the report's ``instead`` says what to do. While ``bulk`` refused such a row, ``verify``
ends not ok too (``refused_unaccepted``). Of two such rows that become one, the lost one counts as missing unless both are equal but for their times. ``reset --yes`` ends
the copy's job and keeps what it wrote; ``reset --wipe-target`` also deletes every row of the org in the PostgreSQL graph, which the copy
started empty: use it before the services run on PostgreSQL, since it deletes what they wrote there too.

The report is JSON on stdout, one event per line on stderr. Exit codes: 0 done, 1 failed, 2 usage, 3 the copy is not exact.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from typing import TYPE_CHECKING, Any

from app.migrations.graph_to_pg.checkpoints import CopyRunning, PooledConnection
from app.migrations.graph_to_pg.ports import UnknownShape
from app.migrations.graph_to_pg.stage import ERROR, USAGE, GraphStage, Stores

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

# Per command: flag -> whether it takes a value. Anything else is a usage error, before any connection is opened.
FLAGS: dict[str, dict[str, bool]] = {
    "fill-source": {},
    "preflight": {"--accept": True},
    "bulk": {"--offline": False, "--online": False, "--workers": True, "--stop-after-batches": True, "--accept": True},
    "verify": {"--sample": True, "--seed": True, "--accept": True},
    "status": {},
    "reset": {"--yes": False, "--wipe-target": False, "--confirm": True},
}
_INTS = ("--workers", "--stop-after-batches", "--sample", "--seed")
# Errors whose text is the copy's own: printed. Any other (a driver's, a store's) is reported by its class only: its text can hold content.
_OWN = (CopyRunning, PooledConnection, UnknownShape)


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
            if f in _INTS and (not v.isdigit() or (int(v) < 1 and f != "--seed")):
                raise Usage(f"{f} takes a whole number{'' if f == '--seed' else ' of at least 1'}")
            flags[f] = int(v) if f in _INTS else v
        else:
            flags[f] = True
    if cmd == "bulk" and "--online" in flags:
        raise Usage("bulk --online needs the change feed, which this version does not have; copy with --offline")
    if cmd == "bulk" and "--offline" not in flags:
        raise Usage("bulk needs --offline")
    if cmd == "verify" and "--seed" in flags and "--sample" not in flags:
        raise Usage("--seed draws the --sample; give --sample too")
    if cmd == "reset" and ("--yes" in flags) == ("--wipe-target" in flags):
        raise Usage("reset ends the running copy's job: say --yes to keep what it wrote, or --wipe-target --confirm ORG_ID to delete it")
    if cmd == "reset" and ("--wipe-target" in flags) != ("--confirm" in flags):
        raise Usage("--wipe-target needs --confirm with the copy's org id, and --confirm goes with --wipe-target")
    return cmd, flags


def read_accept(path: str | None) -> frozenset[tuple[str, str, str]]:
    if path is None:
        return frozenset()
    with open(path, encoding="utf-8") as f:
        rows = json.load(f)
    keys = ("row", "diff", "digest")
    if not isinstance(rows, list) or not all(isinstance(r, dict) and r.keys() - {"refused_because", "instead"} == set(keys) and all(isinstance(r[k], str) for k in keys) for r in rows):
        raise Usage('--accept takes a JSON list of {"row", "diff", "digest"} entries, as a report prints them')
    return frozenset(tuple(r[k] for k in keys) for r in rows)


async def _arango(logger: logging.Logger) -> tuple[Any, Any]:
    from app.config.configuration_service import ConfigurationService
    from app.config.providers.encrypted_store import EncryptedKeyValueStore
    from app.migrations.graph_to_pg.readers.arango import ArangoReader
    from app.services.graph_db.arango.arango_http_provider import (
        ArangoHTTPProvider,
    )

    source = ArangoHTTPProvider(logger, ConfigurationService(logger=logger, key_value_store=EncryptedKeyValueStore(logger=logger)))
    if not await source.connect():
        raise RuntimeError("the ArangoDB graph is unreachable")
    return ArangoReader(source.http_client), source


#: DATA_STORE -> builder of (reader, provider) of that store; the provider's ``disconnect`` closes it.
SOURCES: dict[str, Callable[[logging.Logger], Awaitable[tuple[Any, Any]]]] = {"arangodb": _arango}


async def deployment(logger: logging.Logger) -> Stores:
    from app.core.db import DbConfig, KernelDB
    from app.migrations.graph_to_pg.checkpoints import CheckpointStore
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    store = os.environ.get("DATA_STORE", "arangodb")
    if store not in SOURCES:
        raise Usage(f"DATA_STORE={store!r}: the copy reads from one of {sorted(SOURCES)}")
    missing = [v for v in ("PG_CORE_URL", "PG_JOBS_URL", "PG_MIGRATE_URL") if not os.environ.get(v)]
    if missing:
        raise Usage(f"the copy needs {', '.join(missing)}")
    reader, source = await SOURCES[store](logger)
    db = KernelDB(DbConfig.from_env("connectors"))
    await db.start()
    return Stores(reader, source, PostgresGraphProvider(logger, db), db, CheckpointStore(os.environ["PG_MIGRATE_URL"]), close=source.disconnect)


async def _neo4j(logger: logging.Logger) -> tuple[Any, Any]:
    from app.config.configuration_service import ConfigurationService
    from app.config.providers.encrypted_store import EncryptedKeyValueStore
    from app.migrations.graph_to_pg.readers.neo4j import Neo4jReader
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    source = Neo4jProvider(logger, ConfigurationService(logger=logger, key_value_store=EncryptedKeyValueStore(logger=logger)))
    if not await source.connect():
        raise RuntimeError("the Neo4j graph is unreachable")
    return Neo4jReader(source), source


SOURCES["neo4j"] = _neo4j


def _emit(event: dict[str, Any]) -> None:
    sys.stderr.write(json.dumps(event) + "\n")


async def main(argv: Sequence[str], build: Callable[[logging.Logger], Awaitable[Stores]] = deployment) -> int:
    try:
        cmd, flags = parse(argv)
        accept = read_accept(flags.get("--accept"))
    except (Usage, OSError, json.JSONDecodeError) as e:
        sys.stderr.write(f"graph_to_pg: {e}\n{__doc__}")
        return USAGE
    stores: Stores | None = None
    try:
        stores = await build(logging.getLogger("graph_to_pg"))
        stage = GraphStage(stores, _emit)
        if cmd == "fill-source":
            code, report = await stage.fill_source()
        elif cmd == "preflight":
            code, report, _ = await stage.preflight(accept, nodes=True)
        elif cmd == "bulk":
            code, report = await stage.bulk(workers=flags.get("--workers", 4), stop_after=flags.get("--stop-after-batches"), accept=accept)
        elif cmd == "verify":
            code, report = await stage.verify(sample=flags.get("--sample", 0), seed=flags.get("--seed"), accept=accept)
        elif cmd == "status":
            code, report = await stage.status()
        else:
            code, report = await stage.reset(wipe_org=flags.get("--confirm"))
    except Usage as e:
        code, report = USAGE, {"ok": False, "error": "usage", "detail": str(e)}
    except Exception as e:
        while isinstance(e, ExceptionGroup):      # streams are read in task groups: say what failed, not that a group did
            e = e.exceptions[0]
        code, report = ERROR, {"ok": False, "error": type(e).__name__, **({"detail": str(e)} if isinstance(e, _OWN) else {})}
    finally:
        if stores is not None:
            await stores.jobs.close()
            await stores.db.close()
            if stores.close is not None:
                await stores.close()
    sys.stdout.write(json.dumps(report, sort_keys=True, default=str) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))

