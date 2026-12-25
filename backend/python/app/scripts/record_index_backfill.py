"""Operator command: build the record index documents of a connector instance's records from the graph.

    python -m app.scripts.record_index_backfill --org ORG --connector APP [--connector APP ...] [--restart] [--max-pages N]

One run writes at most ``--max-pages`` pages per connector and prints ``unfinished`` when there are more: run it again. It
resumes at its saved position, so it can be stopped and repeated. A ``write_pending`` connector had a write the index had not
finished; its page is written again on the next run. Exit code 1 when a connector failed, when the stores cannot hold a
record index (the vector store has none, or the graph store does not serve record query rows), or when the org's attribute
catalog cannot be read: then nothing is written.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.modules.record_index.backfill import RecordIndexBackfill

EXIT_FAILED = 1


def _pages(raw: str) -> int:
    n = int(raw)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="record_index_backfill", description=__doc__.split("\n\n")[0])
    parser.add_argument("--org", required=True)
    parser.add_argument("--connector", action="append", required=True, help="connector instance (app) id")
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--max-pages", type=_pages, default=50)
    return parser


def _refuse(reason: str) -> int:
    sys.stderr.write(json.dumps({"error": reason}) + "\n")
    return EXIT_FAILED


async def backfill_connectors(job: RecordIndexBackfill, org_id: str, connectors: list[str], *, restart: bool) -> int:
    code = 0
    for connector in connectors:
        try:
            report = await job.run_connector(org_id, connector, restart=restart)
        except Exception as exc:  # one connector's failure does not stop the others
            sys.stdout.write(f"{org_id}/{connector}  error {type(exc).__name__}\n")
            code = EXIT_FAILED
            continue
        sys.stdout.write(f"{org_id}/{connector}  {report.status.value} written={report.written} "
                         f"deleted={report.deleted} legacy={report.legacy} after={report.after}\n")
    return code


async def _main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    from app.containers.indexing import IndexingAppContainer
    from app.core.org_context import for_org
    from app.modules.attributes.catalog_store import (
        CatalogUnreadable,
        GenerationalCatalogStore,
    )
    from app.modules.indexing.vector_membership_backfill import (
        _resolve_indexing_pipeline,
    )
    from app.modules.record_index.backfill import (
        RecordIndexBackfill,
        unavailable_reason,
    )
    from app.modules.record_index.catalog import CatalogCache
    from app.modules.record_index.stores import ConfigCheckpointStore
    from app.services.permissions.wiring import register_scope_generation

    container = IndexingAppContainer.init("record_index_backfill")
    logger = container.logger()
    graph_provider = await container.graph_provider()
    try:
        reason = unavailable_reason(graph_provider)
        if reason is not None:
            return _refuse(reason)
        pipeline = await _resolve_indexing_pipeline(container)
        index = pipeline.vector_db_service.record_index() if pipeline is not None else None
        if index is None:
            return _refuse("the vector store has no record index")
        config = container.config_service()
        await register_scope_generation(config, logger, serving_switch=False)
        # The org this run acts for: the graph runs every statement under one org (PostgreSQL refuses an unbound one).
        with for_org(args.org, job="record_index_backfill"):
            try:
                catalog = await CatalogCache(GenerationalCatalogStore(config)).catalog(args.org)
            except CatalogUnreadable:
                # Built without its attributes, every document would read as having none of them.
                return _refuse("the attribute catalog of the org cannot be read; sync its connectors and run again")
            job = RecordIndexBackfill(graph_provider, index, ConfigCheckpointStore(config), catalog=catalog,
                                      max_pages=args.max_pages)
            return await backfill_connectors(job, args.org, args.connector, restart=args.restart)
    finally:
        await graph_provider.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
