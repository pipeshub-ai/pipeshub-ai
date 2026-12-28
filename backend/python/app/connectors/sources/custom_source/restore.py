"""Custom sources after their databases were restored from a backup.

A restore brings back access that was taken away since the backup, and a client that was told ``applied`` will not send
those removals again. So the restore runbook marks every source: closed to readers, every push credential and org-wide
grant off, and a new ``restoreId`` by which an entry counts as confirmed once all of it has been sent again.

    python -m app.connectors.sources.custom_source.restore mark
    python -m app.connectors.sources.custom_source.restore open --org <id> --source <id>
    python -m app.connectors.sources.custom_source.restore sources

``sources`` only prints every custom source in the graph, as "<org>/<source>".

``mark`` tries every source: one that fails keeps none of the others from its turn, and the run ends with an error that
names what was not finished. A source named there is closed without
its reason (the log says so) or, where not even that could be written, still open with the access of the backup: do not
start the services until the command has ended without an error. A source closed without its reason stays closed until a
run has stored it; then ``open`` it as any other. Each run gives a new ``restoreId``, so run it before clients start sending
again. ``open`` lifts the limit of a source once every entry is confirmed.

The user service keeps which organisations had a source, and the restored store can say "never" where the graph holds one. ``mark``
first leaves a note in the configuration store; the user service then takes every "never" back before it answers anything
(``restored-marks.service.ts``), whether its schema was upgraded before or after this command.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from typing import TYPE_CHECKING, Any, get_args
from uuid import uuid4

from app import edition_services
from app.config.constants.arangodb import AccessLimit, CollectionNames, PermissionModel
from app.connectors.services.connector_intents import owner_of
from app.connectors.sources.custom_source import old_text
from app.connectors.sources.custom_source.model import Entity, is_custom_source
from app.core.org_context import bound_org_id, for_org
from app.core.org_jobs import for_each_org
from app.services.graph_db.ingest_rows import ingest_rows_for
from app.utils.logger import create_logger

if TYPE_CHECKING:
    import logging
    from collections.abc import Awaitable, Callable

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.services.graph_db.ingest_rows import IngestRows

logger = create_logger("custom_source_restore")

ROWS_PAGE = 1000
_LISTED = 10  # how many of the entries still missing ``open`` names
_JOB = "custom_source_restore"
RESTORED_NOTE = "/migrations/custom_sources_restored_v1"  # read by the Node API: configPaths.customSourcesRestored


class NotOpened(Exception):
    """The source stays closed; the message says why."""


async def for_each_source(
    graph_provider: Any, job: str, step: Callable[[str, str, dict], Awaitable[None]], log: logging.Logger,  # noqa: ANN401
    not_finished: list[str] | None = None,
) -> list[str]:
    """``step(org_id, connector_id, source)`` for every custom source of every org; one that fails keeps none of the
    others from its turn. Returns the ids of the orgs where something failed; ``not_finished`` gets each source that did,
    as "<org>/<source>"."""

    async def each(org_id: str) -> None:
        apps = await graph_provider.get_nodes_by_filters(
            CollectionNames.APPS.value, {"orgId": org_id}, raise_on_error=True)
        failed = 0
        for source in apps:
            if owner_of(source) != org_id or not is_custom_source(source) or source.get("status") == "DELETING":
                continue
            connector_id = source.get("_key") or source["id"]
            try:
                await step(org_id, connector_id, source)
            except Exception as e:
                failed += 1
                if not_finished is not None:
                    not_finished.append(f"{org_id}/{connector_id}")
                # The class only: an exception's text can carry user data.
                log.error("Custom source %s was not finished: %s", connector_id, type(e).__name__)
        if failed:
            raise RuntimeError(f"{failed} custom sources were not finished")

    return await for_each_org(graph_provider, job, each, log, raise_on_error=True)


async def mark_restored(
    graph_provider: Any, open_processor: Callable[[str], Awaitable[Any]],  # noqa: ANN401
    not_finished: list[str] | None = None,
) -> list[str]:
    """Closes and marks every custom source of every org; see ``for_each_source`` for what is returned."""

    async def mark(org_id: str, connector_id: str, source: dict) -> None:
        await _mark(await open_processor(org_id), connector_id, source)

    return await for_each_source(graph_provider, _JOB, mark, logger, not_finished)


async def list_sources(graph_provider: Any) -> tuple[list[str], list[str]]:  # noqa: ANN401
    """Prints every custom source of every org; returns them, and the orgs that could not be read."""
    found: list[str] = []

    async def note(org_id: str, connector_id: str, _source: dict) -> None:
        found.append(f"{org_id}/{connector_id}")
        sys.stdout.write(f"{org_id}/{connector_id}\n")

    failed = await for_each_source(graph_provider, _JOB, note, logger)
    return found, failed


async def _mark(processor: Any, connector_id: str, source: dict) -> None:  # noqa: ANN401
    # A source that was closed for good already (not by us, and not by start-up's check) is never opened by us.
    ours = bool(source.get("closedForResync")) or source.get("accessLimit") != AccessLimit.NONE.value \
        or bool(source.get("accessCheckPending"))
    try:
        # One write: the limit and why. ``accessCheckPending``, which refuses pushes, goes with it.
        await processor.close_for_resync(connector_id, {
            "resyncRequired": True, "restoreId": str(uuid4()), "ingestCredentials": [], "orgGrantsAllowed": False,
            # A source that was closed before keeps the reason it has for that.
            "closedForResync": ours, **({"resyncReason": "restore"} if ours else {}),
        })
    except Exception:
        if ours:
            await _close_without_reason(processor, connector_id)
        raise


async def _close_without_reason(processor: Any, connector_id: str) -> None:  # noqa: ANN401
    """For a source whose reason could not be stored: closed all the same. Start-up leaves it so, since it opens only
    what it knows the reason of, and a repeated run stores the reason."""
    try:
        # With the note that the closing is ours, so that the repeated run does not take it for one that is there for good.
        await processor.close_for_resync(connector_id, {"closedForResync": True})
    except Exception:
        await processor.set_access_limit(connector_id, AccessLimit.NONE)
    logger.error("Custom source %s is closed, but the reason could not be stored", connector_id)


async def open_source(
    graph_provider: Any, processor: Any, org_id: str, connector_id: str, *, rows: IngestRows | None = None,  # noqa: ANN401
) -> None:
    """Lifts the limit ``mark_restored`` set, or raises ``NotOpened``. The caller has checked who asks, and has bound
    the org."""
    if not org_id or bound_org_id() != org_id:
        raise NotOpened("There is no source here waiting to be opened.")
    source = await graph_provider.get_document(connector_id, CollectionNames.APPS.value, raise_on_error=True)
    if not source or owner_of(source) != org_id or not is_custom_source(source) or not source.get("resyncRequired"):
        raise NotOpened("There is no source here waiting to be opened.")
    store = rows or ingest_rows_for(graph_provider)
    # shortcut: nothing closes the unconfirmed entries yet, so a source with any stays closed.
    count, first = await _unconfirmed(store, org_id, connector_id, source.get("restoreId"))
    if count:
        raise NotOpened(
            f"{count} {'entry has' if count == 1 else 'entries have'} not been sent again since the restore: {', '.join(first)}"
            f"{', and more' if count > len(first) else ''}. Send them all, with their container and parent, then try again.")
    current = await edition_services.custom_source_edition().can_update_shared_access()
    await old_text.drain(processor.data_store_provider, org_id, connector_id)
    if not await processor.reopen_after_resync(
        connector_id, PermissionModel.RECORD_LEVEL, only_unshared=not current, restore_id=source.get("restoreId"),
    ):
        raise NotOpened(
            "The source changed meanwhile. It stays closed; try again." if current else
            "The source holds access for groups or for the whole organization, which this installation cannot keep up to date "
            "now, or it changed meanwhile. It stays closed.")


async def _unconfirmed(
    store: IngestRows, org_id: str, connector_id: str, restore_id: str | None,
) -> tuple[int, list[str]]:
    """How many entries were not sent again in full, and the first of them as "<kind> '<the source's own id>'"."""
    count, first = 0, []
    for entity in get_args(Entity):
        after = None
        while True:
            page = await store.page(org_id, connector_id, entity, after, ROWS_PAGE)
            missing = [r for r in page.rows if r.state in ("live", "undefined") and r.restore_id != restore_id]
            count += len(missing)
            # repr: the id is the client's text and goes to a terminal.
            first += [f"{entity} {r.external_id!r}" for r in missing[:_LISTED - len(first)]]
            after = page.next
            if after is None:
                break
    return count, first


async def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Custom sources after a restore from backup")
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("mark", help="close every custom source until its client has sent everything again; run it before the services start")
    actions.add_parser("sources", help="print every custom source in the graph as <organisation>/<source>; changes nothing")
    opening = actions.add_parser("open", help="open one source again")
    opening.add_argument("--org", required=True)
    opening.add_argument("--source", required=True)
    args = parser.parse_args(argv)

    container = edition_services.connector_app_container().init(_JOB)
    if (on_command := edition_services.custom_source_edition().on_command) is not None:
        on_command(container)
    # Not through the container's data store: an edition may start work of the running service when that is made.
    graph_provider = await container.graph_provider()

    async def open_processor(org_id: str) -> DataSourceEntitiesProcessor:
        """As the service makes it, on a store and settings of this org alone."""
        config, store = await edition_services.scope_org_resources(
            container, edition_services.build_graph_data_store(logger, graph_provider, org_id), org_id)
        processor = edition_services.get_data_entities_processor_cls()(logger, store, config)
        processor.org_id = org_id
        return processor

    try:
        if args.action == "sources":
            _, failed = await list_sources(graph_provider)
            return 1 if failed else 0
        if args.action == "mark":
            # First, so that no failure below can leave it out.
            if not await container.config_service().set_config(RESTORED_NOTE, {"id": str(uuid4())}, raise_on_error=True):
                raise RuntimeError("The note for the user service could not be stored; do not start the services")
            sources: list[str] = []
            failed = await mark_restored(graph_provider, open_processor, sources)
            if failed:
                sys.stderr.write(
                    f"Not finished for organisations: {', '.join(failed)}. "
                    f"Sources: {', '.join(sources) or 'could not be listed'}.\n"
                    "Each is closed without its reason, or still open with the access of the backup (the log says which). "
                    "Run this again, and do not start the services until it has ended without an error.\n")
                return 1
            return 0
        with for_org(args.org, job=_JOB):
            await open_source(graph_provider, await open_processor(args.org), args.org, args.source)
        return 0
    except NotOpened as e:
        sys.stderr.write(f"{e}\n")
        return 1
    finally:
        await graph_provider.disconnect()


if __name__ == "__main__":
    sys.exit(asyncio.run(_main(sys.argv[1:])))
