"""Operator command: remove deleted records' text from stored conversations now, instead of at the janitor's next run.

    python -m app.scripts.conversation_record_redaction [--org ORG] [--dry-run] [--max-batches N]

Runs the ``conversationRecordRedaction`` janitor task's batches (the delete intents left, then the sweep) to the end,
over every org or only ``--org`` (its intents and records alone, never another org's), and prints the totals as one
JSON line. It keeps no cursor of its own, so it can be stopped and run again: a second run
finds nothing left. Exit code 1 when a batch failed (Node or the graph could not answer); nothing of that batch was
redacted.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.task import JanitorTask

EXIT_FAILED = 1


def _batches(raw: str) -> int:
    n = int(raw)
    if n < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return n


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="conversation_record_redaction", description=__doc__.split("\n\n")[0])
    parser.add_argument("--org", help="only this org")
    parser.add_argument("--dry-run", action="store_true", help="count what would be redacted, change nothing")
    parser.add_argument("--max-batches", type=_batches, default=100_000)
    return parser


async def sweep(
    task: JanitorTask,
    graph: IGraphDBProvider,
    config: ConfigurationService,
    logger: Logger,
    *,
    dry_run: bool = False,
    max_batches: int = 100_000,
) -> dict[str, Any]:
    """The task's batches until it is done or a batch fails; the totals and whether it finished."""
    from app.core.org_context import system
    from app.utils.time_conversion import get_epoch_timestamp_in_ms

    totals: dict[str, Any] = {"processed": 0, "redacted": 0, "skipped": 0, "failed": 0, "finished": False}
    cursor: dict[str, Any] = {}
    for _ in range(max_batches):
        ctx = SimpleNamespace(
            graph_provider=graph, raw_config_service=config, cursor=cursor, dry_run=dry_run, logger=logger,
            now_ms=get_epoch_timestamp_in_ms(),
        )
        try:
            with system("conversation_record_redaction"):
                result = await task.run_batch(ctx)  # type: ignore[arg-type]
        except Exception as exc:
            # A failed batch counts nothing (intents it settled before the failure stay settled); a second run starts
            # again from the first org.
            logger.warning("conversation_record_redaction.batch_failed", extra={"error_type": type(exc).__name__})
            totals["failed"] += 1
            return totals
        totals["processed"] += result.processed
        totals["redacted"] += result.deleted
        totals["skipped"] += result.skipped
        totals["failed"] += result.failed
        if result.failed:
            return totals
        nxt = result.cursor or {}
        if not result.more:
            totals["finished"] = True
            return totals
        cursor = nxt
    return totals


async def _main(argv: list[str]) -> int:
    args = build_parser().parse_args(argv)
    from app.containers.indexing import IndexingAppContainer
    from app.services.janitor.tasks.conversation_record_redaction import (
        ConversationRecordRedactionTask,
    )

    container = IndexingAppContainer.init("conversation_record_redaction")
    graph_provider = await container.graph_provider()
    try:
        totals = await sweep(
            ConversationRecordRedactionTask(only_org=args.org, redact_unasked=True), graph_provider, container.config_service(),
            container.logger(),
            dry_run=args.dry_run, max_batches=args.max_batches,
        )
    finally:
        await graph_provider.disconnect()
    sys.stdout.write(json.dumps(totals) + "\n")
    return EXIT_FAILED if totals["failed"] else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
