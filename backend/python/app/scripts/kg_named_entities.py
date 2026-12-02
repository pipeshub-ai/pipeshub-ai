"""Consolidate duplicate named entities and reconcile org ``sameAs`` links.

Dry-run by default across every mutating command; pass ``--apply`` to write.
Every statement runs under an explicit ``for_org(args.org)`` binding so
PostgreSQL and Arango/Neo4j scoping behave identically.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import TYPE_CHECKING, TextIO

from app.modules.named_entities.consolidation import (
    DEFAULT_CONSOLIDATION_KINDS,
    NamedEntityConsolidator,
    UnmergeConflictError,
    validate_consolidation_kinds,
)
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.extractor import indexing_llm_or_none
from app.modules.named_entities.org_linking import reconcile_named_entity_org_links

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.modules.transformers.entity_vectorstore import EntityVectorStore
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

EXIT_PARTIAL = 1
EXIT_INVALID = 2
EXIT_FAILED = 3


def _add_org(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--org", required=True, help="organisation id to operate on")


def _add_apply(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--apply", action="store_true", help="write changes (default: dry run)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kg_named_entities",
        description="Named-entity consolidation and org-linking CLI (dry-run unless --apply).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    cand = sub.add_parser("candidates", help="list candidate pairs with shared graph evidence")
    _add_org(cand)
    cand.add_argument("--kind", action="append", dest="kinds", help="entity kind (default: organization)")
    cand.add_argument("--max-pairs", type=int, default=500)

    consolidate = sub.add_parser("consolidate", help="confirm and merge duplicate named entities")
    _add_org(consolidate)
    consolidate.add_argument("--kind", action="append", dest="kinds", help="entity kind (default: organization)")
    consolidate.add_argument("--max-pairs", type=int, default=500)
    _add_apply(consolidate)

    merge = sub.add_parser("merge", help="merge one named entity into a surviving entity")
    _add_org(merge)
    merge.add_argument("--winner", required=True)
    merge.add_argument("--loser", required=True)
    _add_apply(merge)

    unmerge = sub.add_parser("unmerge", help="reverse a named-entity merge")
    _add_org(unmerge)
    unmerge.add_argument("--loser", required=True)
    _add_apply(unmerge)

    sweep = sub.add_parser("sweep-stray", help="move stray mention edges left on a merged entity")
    _add_org(sweep)
    sweep.add_argument("--loser", required=True)
    _add_apply(sweep)

    link_orgs = sub.add_parser("link-orgs", help="reconcile sameAs links to external organisations")
    _add_org(link_orgs)
    link_orgs.add_argument("--page-size", type=int, default=200)
    _add_apply(link_orgs)

    return parser


async def run(
    args: argparse.Namespace,
    consolidator: NamedEntityConsolidator,
    out: TextIO,
) -> int:
    """Execute one parsed CLI subcommand, writing one JSON line per result."""
    failures = 0

    def emit(**payload: object) -> None:
        out.write(json.dumps(payload, default=str) + "\n")

    dry_run = not getattr(args, "apply", False)
    org = args.org

    if args.command == "candidates":
        kinds = validate_consolidation_kinds(getattr(args, "kinds", None) or DEFAULT_CONSOLIDATION_KINDS)
        raw = await consolidator.find_candidate_pairs(
            org, kinds, max_pairs=args.max_pairs, persist_cursor=False,
        )
        evidence = await consolidator.gather_evidence(org, raw)
        for ev in evidence:
            emit(
                kind=ev.left.kind,
                winner=ev.winner.key,
                winner_name=ev.winner.name,
                loser=ev.loser.key,
                loser_name=ev.loser.name,
                shared_records=len(ev.shared_records),
                shared_comentions=len(ev.shared_comentions),
            )
    elif args.command == "consolidate":
        kinds = validate_consolidation_kinds(getattr(args, "kinds", None) or DEFAULT_CONSOLIDATION_KINDS)
        summary = await consolidator.consolidate_org(org, kinds, dry_run=dry_run, max_pairs=args.max_pairs)
        for item in summary.merges:
            if not item.index_refreshed or not item.org_links_reconciled:
                failures += 1
            emit(
                action="merge",
                winner=item.winner_key,
                loser=item.loser_key,
                edges=item.edges_moved,
                dry_run=item.dry_run,
                index_refreshed=item.index_refreshed,
                org_links_reconciled=item.org_links_reconciled,
            )
        for failed in getattr(summary, "failed_merges", ()) or ():
            failures += 1
            emit(
                action="merge_failed",
                winner=failed.winner_key,
                loser=failed.loser_key,
                error_type=failed.error_type,
                partial_commit=failed.partial_commit,
            )
    elif args.command == "merge":
        res = await consolidator.merge(org, args.winner, args.loser, dry_run=dry_run)
        if not res.index_refreshed or not res.org_links_reconciled:
            failures += 1
        emit(
            action="merge",
            winner=res.winner_key,
            loser=res.loser_key,
            edges=res.edges_moved,
            dry_run=res.dry_run,
            index_refreshed=res.index_refreshed,
            org_links_reconciled=res.org_links_reconciled,
        )
    elif args.command == "unmerge":
        res = await consolidator.unmerge(org, args.loser, dry_run=dry_run)
        if not res.index_refreshed or not res.org_links_reconciled:
            failures += 1
        emit(
            action="unmerge",
            winner=res.winner_key,
            loser=res.loser_key,
            edges=res.edges_moved,
            dry_run=res.dry_run,
            index_refreshed=res.index_refreshed,
            org_links_reconciled=res.org_links_reconciled,
        )
    elif args.command == "sweep-stray":
        res = await consolidator.sweep_stray(org, args.loser, dry_run=dry_run)
        if not res.index_refreshed or not res.org_links_reconciled:
            failures += 1
        emit(
            action="sweep-stray",
            winner=res.winner_key,
            loser=res.loser_key,
            edges=res.edges_moved,
            dry_run=res.dry_run,
            index_refreshed=res.index_refreshed,
            org_links_reconciled=res.org_links_reconciled,
        )
    elif args.command == "link-orgs":
        linked = await reconcile_named_entity_org_links(
            consolidator.graph, org, page_size=args.page_size, dry_run=dry_run,
        )
        emit(
            action="link-orgs",
            entities_checked=linked.entities_checked,
            links=linked.links_written,
            dry_run=linked.dry_run,
        )
    else:
        raise ValueError(f"unknown command {args.command!r}")

    return EXIT_PARTIAL if failures else 0


async def execute(
    args: argparse.Namespace,
    graph_provider: IGraphDBProvider,
    make_consolidator: Callable[[EntityVectorStore | None], NamedEntityConsolidator],
    open_store: Callable[[], Awaitable[EntityVectorStore | None]],
    logger: Logger,
    out: TextIO,
    err: TextIO,
) -> int:
    """Run ``args`` against an open graph and disconnect it cleanly."""
    try:
        if getattr(args, "apply", False) and await graph_provider.ensure_schema() is False:
            err.write(json.dumps({"error": "graph schema setup did not complete; requested command did not run"}) + "\n")
            return EXIT_FAILED
        store_required = getattr(args, "apply", False) and args.command in {
            "consolidate", "merge", "unmerge", "sweep-stray",
        }
        try:
            entity_store = await open_store()
        except Exception as exc:
            if store_required:
                logger.warning("kg_named_entities: entity store unavailable error=%s", type(exc).__name__)
                err.write(json.dumps({"error": "entity vector store unavailable; requested command did not run"}) + "\n")
                return EXIT_FAILED
            logger.warning("kg_named_entities: entity store unavailable; continuing without index updates")
            entity_store = None
        return await run(args, make_consolidator(entity_store), out)
    except UnmergeConflictError as exc:
        err.write(json.dumps({
            "action": "unmerge",
            "loser": getattr(args, "loser", ""),
            "status": "partial",
            "pending": True,
            "error": str(exc),
        }) + "\n")
        return EXIT_FAILED
    except ValueError as exc:
        err.write(json.dumps({"error": str(exc)}) + "\n")
        return EXIT_INVALID
    except Exception as exc:
        logger.exception("kg_named_entities: %s failed", args.command)
        err.write(json.dumps({"error": type(exc).__name__}) + "\n")
        return EXIT_FAILED
    finally:
        await graph_provider.disconnect()


async def _main(argv: list[str]) -> int:
    from app.containers.indexing import IndexingAppContainer
    from app.core.org_context import for_org

    args = build_parser().parse_args(argv)
    container = IndexingAppContainer.init("kg_named_entities")
    logger = container.logger()
    try:
        graph_provider = await container.graph_provider()
    except Exception as exc:
        logger.exception("kg_named_entities: graph unavailable")
        sys.stderr.write(json.dumps({"error": type(exc).__name__}) + "\n")
        return EXIT_FAILED

    config_service = container.config_service()

    async def _llm_for_org(org_id: str) -> object | None:
        llm, *_ = await indexing_llm_or_none(
            config_service,
            frozenset({EntityKind.ORGANIZATION}),
            org_id=org_id,
            shard_key="named_entity_consolidation",
        )
        return llm

    with for_org(args.org, job="kg_named_entities"):
        return await execute(
            args,
            graph_provider,
            lambda store: NamedEntityConsolidator(
                graph_provider=graph_provider,
                entity_store=store,
                config_service=config_service,
                llm_factory=_llm_for_org,
                logger_=logger,
            ),
            container.entity_vector_store,
            logger,
            sys.stdout,
            sys.stderr,
        )


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
