"""One-time backfill of a code file's scope (``connectorId``, ``recordGroupId``) and a record group's ``repoKey`` (F-CODEPATH).

A path is looked up within its connector and repo by those fields; until the backfill has run, the lookup reads every code file at the path, as
before. Batches are idempotent and resume where a stopped run left off. Only when no batch finds work is the marker written, so a run cut short
leaves lookups on the old path.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import system
from app.core.org_jobs import for_each_org
from app.services.graph_db.interface.graph_db_provider import ScopeCursor

if TYPE_CHECKING:
    from logging import Logger

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MARKER = "code-path-scope-v1"
# A batch resumes after the last key the walk examined (ScopeCursor), so the walk reads each code file once.
_BATCH = 5000
_IDLE_PASSES = 100


def marker_key(org_id: str) -> str:
    # A sync point key is unique across the store on Neo4j and ArangoDB.
    return f"{MARKER}/{org_id}"


async def scope_ready(graph_provider: IGraphDBProvider, org_id: str) -> bool:
    """Whether this org's code files and record groups carry their scope (the backfill's marker)."""
    point = await graph_provider.get_sync_point(marker_key(org_id), CollectionNames.SYNC_POINTS.value, raise_on_error=True)
    return bool(point and point.get("done") is True)


async def run_code_path_scope_backfill(graph_provider: IGraphDBProvider, logger: Logger) -> int:
    """Backfill every organisation and mark each once none of its rows is left. Returns how many rows were updated.

    The cost follows the work, not the number of organisations: orgs already marked are skipped on a marker read, and the others are filled by
    pages across all orgs (one pass over the code files, not one per org). When nothing is pending anywhere, the unmarked orgs are only marked.
    An org the global pass cannot finish is checked on its own, stays unmarked (one WARNING), and the others are still marked.
    Only real organisations are walked: an external organisation (a named entity or account of an org, ``parentOrgId``) holds no code files."""
    total = 0
    unmarked: list[str] = []

    async def find_unmarked(org_id: str) -> None:
        if not await scope_ready(graph_provider, org_id):
            unmarked.append(org_id)
    # A failed org list raises: the run is then not taken as done.
    await for_each_org(graph_provider, "code_path_scope_scan", find_unmarked, logger, raise_on_error=True)
    if not unmarked:
        return 0

    idle, settled = 0, False
    try:
        with system("code_path_scope_backfill"):
            cursor = ScopeCursor()
            while True:
                updated = await graph_provider.backfill_code_path_scope(_BATCH, cursor=cursor)
                total += updated
                if updated or not cursor.exhausted:
                    idle = 0
                    continue
                # Walked to the end with nothing updated. A writer may have filled what a batch picked, or a row was written behind the cursor:
                # done only when none is left, else walk again from the start.
                if not await graph_provider.code_path_scope_pending():
                    settled = True
                    break
                idle += 1
                cursor = ScopeCursor()
                if idle >= _IDLE_PASSES:
                    raise RuntimeError("code path scope backfill made no progress; it runs again at the next start")
    except Exception as exc:
        # The class only: an exception's text can carry user data. Each org is then judged on its own below.
        logger.warning("code_path_scope_backfill global pass stopped error=%s", type(exc).__name__)

    # Nothing pending anywhere: every unmarked org is done, with no further read of the code files. Otherwise each is asked for itself.
    async def mark(org_id: str) -> None:
        if org_id not in unmarked_set:
            return
        if not settled and await graph_provider.code_path_scope_pending(org_id=org_id):
            raise RuntimeError("code path scope rows remain; it runs again at the next start")
        await graph_provider.upsert_sync_point(marker_key(org_id), {"orgId": org_id, "done": True}, CollectionNames.SYNC_POINTS.value)
    unmarked_set = set(unmarked)
    failed = await for_each_org(graph_provider, "code_path_scope_mark", mark, logger, raise_on_error=True)
    logger.info("Code path scope backfill: %d row(s) updated, %d org(s) left unmarked", total, len(failed))
    return total
