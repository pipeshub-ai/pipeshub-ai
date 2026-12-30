"""The copy's command line in a process of its own, against the test stores, so a test can kill it mid-copy.

    python -m tests.integration.graph_to_pg.child ARANGO_DATABASE COMMAND [FLAGS...]

Small pages (many per collection), so a kill falls inside a collection. Events go to stderr as the command line writes them.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys

from app.core.db import DbConfig, KernelDB
from app.migrations.graph_to_pg import stage
from app.migrations.graph_to_pg.__main__ import main
from app.migrations.graph_to_pg.checkpoints import CheckpointStore
from app.migrations.graph_to_pg.model import EDGE, NODE
from app.migrations.graph_to_pg.readers.arango import ArangoReader
from app.migrations.graph_to_pg.stage import Stores
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.integration.real_graph import connect_arango

LOG = logging.getLogger("graph-to-pg-child")


async def run(database: str, argv: list[str]) -> int:
    stage.PAGE = {NODE: 20, EDGE: 100}
    arango = await connect_arango(LOG, database)

    async def build(_logger: logging.Logger) -> Stores:
        db = KernelDB(DbConfig.from_env("connectors"))
        await db.start()
        return Stores(ArangoReader(arango.http_client), arango, PostgresGraphProvider(LOG, db), db, CheckpointStore(os.environ["PG_TEST_MIGRATE_URL"]),
                      close=arango.disconnect)
    return await main(argv, build)


if __name__ == "__main__":
    sys.exit(asyncio.run(run(sys.argv[1], sys.argv[2:])))
