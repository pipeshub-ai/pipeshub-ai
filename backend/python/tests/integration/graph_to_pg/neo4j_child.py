"""The copy's command line in a process of its own, against the test's Neo4j and PostgreSQL, so a test can kill it mid-copy.

    python -m tests.integration.graph_to_pg.neo4j_child COMMAND [FLAGS...]

Small pages, so a kill falls inside a stream, and inside a start node that holds more relationships than a page. Events go to stderr as the
command line writes them.
"""
from __future__ import annotations

import asyncio
import logging
import os
import sys

import pytest

from app.core.db import DbConfig, KernelDB
from app.migrations.graph_to_pg import stage
from app.migrations.graph_to_pg.__main__ import main
from app.migrations.graph_to_pg.checkpoints import CheckpointStore
from app.migrations.graph_to_pg.model import EDGE, NODE
from app.migrations.graph_to_pg.readers.neo4j import Neo4jReader
from app.migrations.graph_to_pg.stage import Stores
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from tests.integration.real_graph import connect_neo4j

LOG = logging.getLogger("graph-to-pg-child")


async def run(argv: list[str]) -> int:
    stage.PAGE = {NODE: 20, EDGE: 7}
    neo4j = await connect_neo4j(LOG, pytest.MonkeyPatch())

    async def build(_logger: logging.Logger) -> Stores:
        db = KernelDB(DbConfig.from_env("connectors"))
        await db.start()
        return Stores(Neo4jReader(neo4j), neo4j, PostgresGraphProvider(LOG, db), db, CheckpointStore(os.environ["PG_TEST_MIGRATE_URL"]),
                      close=neo4j.disconnect)
    return await main(argv, build)


if __name__ == "__main__":
    sys.exit(asyncio.run(run(sys.argv[1:])))
