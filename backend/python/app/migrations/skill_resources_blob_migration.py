"""Skill files move from the graph to blob storage.

Skills and skill versions written before blob storage hold their bundled files inline
(`resourcePaths`/`resourceContents`). This stores each file as a blob document and leaves
only metadata in the graph (`GraphSkillStore.move_inline_files`). Readers accept both
shapes, so a pass that stops halfway changes nothing anyone sees.

Org by org, one skill at a time, on one replica at a time: the replica that loses the
lock stops at once. Idempotent: a moved document holds no inline files. A document that
cannot be moved now (edited throughout its move) is left for the next pass; one whose file
columns cannot be paired up is skipped and logged, since no pass can move it. The flag is
set once a pass moved nothing and left nothing behind, so the pass that sets it has seen
every document already moved (a writer that put inline files back meanwhile is caught).
Until then the job runs again later, waiting longer after each pass that failed.

One way. Once a document is moved, a version of the app from before blob storage cannot
read its files, and its writes of a moved skill put inline files back beside the moved
ones. So every Python service that reads or writes skills is upgraded together, and there
is no rolling back past this release once the job ran.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from app.agents.agent_loop.skills.graph_store import GraphSkillStore, SkillVisibility
from app.config.constants.arangodb import CollectionNames
from app.core.org_jobs import for_each_org
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from logging import Logger

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MIGRATION_FLAG_KEY = "/migrations/skill_resources_blob_v1"
MIGRATION_JOB = "skill-resources-blob-migration"
LEADER_KEY = "skill_resources_blob_migration:leader"
# Never stamped on a document: moving files is not an edit.
MIGRATION_IDENTITY = "system:skill-resources-migration"
# A pass in one run confirms the one before it (see the module docstring).
_PASSES_PER_RUN = 2


async def migrate_org(
    graph: IGraphDBProvider, org_id: str, keep_lead: Callable[[], Awaitable[bool]] | None = None,
) -> dict[str, int]:
    """Moves one org's skills. Only names are listed (no document is read whole until its skill's turn), and the
    lock is renewed after each skill: once it is not, another replica may run the job, so this stops there
    (``lead_lost`` is 1)."""
    store = GraphSkillStore(graph, org_id, MIGRATION_IDENTITY, visibility=SkillVisibility.everyone())
    names: set[str] = set()
    for collection in (CollectionNames.AGENT_SKILLS.value, CollectionNames.AGENT_SKILL_VERSIONS.value):
        docs = await graph.get_nodes_by_filters(collection, {"orgId": org_id}, return_fields=["name"], raise_on_error=True)
        names.update(str(d["name"]) for d in docs if d.get("name"))
    counts = {"skills": len(names), "moved": 0, "later": 0, "unreadable": 0, "lead_lost": 0}
    for name in sorted(names):
        moved, later, unreadable = await store.move_inline_files(name)
        counts["moved"] += moved
        counts["later"] += later
        counts["unreadable"] += unreadable
        if keep_lead is not None and not await keep_lead():
            counts["lead_lost"] = 1
            break
    return counts


async def migrate_all_orgs(
    graph: IGraphDBProvider, logger: Logger, keep_lead: Callable[[], Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """One pass over every org. ``failed_org_ids`` lists the orgs whose pass raised; ``lead_lost`` says the pass
    stopped because another replica may lead now (`for_each_org` would carry on with the next org)."""
    totals: dict[str, Any] = {"skills": 0, "moved": 0, "later": 0, "unreadable": 0, "lead_lost": False}

    async def work(org_id: str) -> None:
        if totals["lead_lost"]:
            return
        counts = await migrate_org(graph, org_id, keep_lead)
        totals["lead_lost"] = bool(counts.pop("lead_lost"))
        for key, value in counts.items():
            totals[key] += value

    failed = await for_each_org(graph, MIGRATION_JOB, work, logger, raise_on_error=True, external=True)
    totals["failed_org_ids"] = failed
    return totals


def _complete(counts: dict[str, Any]) -> bool:
    return counts["later"] == 0 and not counts["failed_org_ids"] and not counts["lead_lost"]


async def run_skill_resources_blob_migration(
    config_service: ConfigurationService, graph: IGraphDBProvider, logger: Logger,
    keep_lead: Callable[[], Awaitable[bool]] | None = None,
) -> dict[str, Any]:
    """Passes until one moves nothing (at most `_PASSES_PER_RUN`), unless the flag says it is done.
    ``{"done": bool, ...counts of the last pass}``; ``moved`` adds up every pass of the run."""
    flag = await config_service.get_config(MIGRATION_FLAG_KEY, use_cache=False)
    if isinstance(flag, dict) and flag.get("done") is True:
        return {"done": True, "skipped": True}
    counts = await migrate_all_orgs(graph, logger, keep_lead)
    moved = counts["moved"]
    for _ in range(_PASSES_PER_RUN - 1):
        if not _complete(counts) or counts["moved"] == 0:
            break
        counts = await migrate_all_orgs(graph, logger, keep_lead)
        moved += counts["moved"]
    done = _complete(counts) and counts["moved"] == 0
    summary = {
        "skills": counts["skills"], "moved": moved, "later": counts["later"], "unreadable": counts["unreadable"],
        "failed_orgs": len(counts["failed_org_ids"]),
    }
    if done:
        await config_service.set_config(
            MIGRATION_FLAG_KEY, {"done": True, **summary, "timestamp": get_epoch_timestamp_in_ms()},
        )
    logger.info(
        "Skill files to blob storage: %s skill(s), %s document(s) moved, %s left for the next pass, "
        "%s unreadable (skipped), %s org(s) failed%s%s",
        summary["skills"], moved, summary["later"], summary["unreadable"], summary["failed_orgs"],
        ", stopped: another replica leads" if counts["lead_lost"] else "",
        ", done" if done else "",
    )
    if counts["failed_org_ids"]:
        logger.warning("Skill files to blob storage failed for org(s): %s", ", ".join(counts["failed_org_ids"]))
    return {"done": done, **summary, "lead_lost": counts["lead_lost"]}


async def run_skill_resources_blob_migration_loop(
    app_container: Any,
    graph: IGraphDBProvider,
    *,
    startup_grace_seconds: float = 120,
    retry_seconds: float = 600,
    max_retry_seconds: float = 6 * 3600,
) -> None:
    """Passes on whichever replica holds the lock, until one leaves nothing behind. Waits first: the files go
    through the storage service, which may still be starting. After a pass that failed (an org failed, or the
    run raised: blob storage unreachable or misconfigured), the wait doubles, up to ``max_retry_seconds``."""
    from app.modules.indexing.vector_membership_backfill import (
        VectorMembershipBackfillLeaderLock,
    )
    from app.services.messaging.utils import MessagingUtils

    logger = app_container.logger()
    config_service = app_container.config_service()
    owner = f"{MIGRATION_JOB}:{uuid4().hex}"
    await asyncio.sleep(startup_grace_seconds)
    delay = retry_seconds
    while True:
        lock = None
        failed = False
        try:
            redis_config = await MessagingUtils._get_redis_config(app_container)
            lock = VectorMembershipBackfillLeaderLock(logger, redis_config, owner, key=LEADER_KEY)
            if await lock.try_acquire():
                result = await run_skill_resources_blob_migration(config_service, graph, logger, lock.refresh)
                if result.get("done"):
                    return
                failed = bool(result.get("failed_orgs"))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            failed = True
            logger.error(
                "Skill files to blob storage stopped; it resumes in %ss: %s: %s", int(delay), type(e).__name__, e,
                exc_info=True,
            )
        finally:
            if lock is not None:
                await lock.release()
                await lock.close()
        if not failed:
            delay = retry_seconds  # a pass that failed nothing ends the back-off now, not after one more long wait
        await asyncio.sleep(delay)
        if failed:
            delay = min(delay * 2, max_retry_seconds)
