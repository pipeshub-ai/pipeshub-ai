"""The people merge job: one person node per account in an identity namespace.

A connector in a namespace (``connectors/core/interfaces/connector/identity.py``) keys the people it names by the
namespace, so every connector in it finds one node per account. Nodes written before the connector joined the
namespace carry its own key (``"<connector id>:<source user id>"``), and a pod of an older build keeps writing such
keys during a rolling upgrade. This job folds every node of one account into one, stored under the namespace key.
People are grouped by their source key only, never by name or email.

No record may lose or double a person at any commit, although a connector's resolver reads a person's id and
writes the record's edge to it later, without a lock (``record_people._PersonResolver``). So a merge has two phases:

1. ``mark_people_merged`` takes the folded nodes off their lookup keys in one transaction, so no reader finds them
   again, and stores the survivor under the namespace key.
2. ``move_merged_person_relations`` moves a folded node's edges to the survivor in bounded batches, one transaction
   each; it also moves an edge a resolver wrote after phase 1 from an id it had read before. Only after
   ``MERGE_DELETE_GRACE_S``, longer than any record transaction lives, is the folded node deleted, and only when it
   has no edge left (``delete_merged_person``).

The survivor of a group is a node with an email (one already under the namespace key first, else the oldest), else
the node under the namespace key, else the oldest (``createdAtTimestamp``, then id), so every run picks the same one.
A node with an email is never folded: the email is how grants, CRM edges and the promotion to a user find a person.
Nor is one that holds any edge other than an entity relation, so a merge never moves access.

It runs after every sync run of a connector in a namespace, and is idempotent and re-runnable. A settled org costs
one index range read per connector of the namespace and one for the folded nodes: it reads only legacy-keyed people.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.connectors.core.interfaces.connector.identity import (
    connectors_in,
    identity_namespace,
    legacy_source_key,
)
from app.models.entities import app_source
from app.services.graph_db.common.people_merge import MERGED_KEY_PREFIX
from app.utils import error_class
from app.utils.logging_fields import log_event
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

# People read per page.
MERGE_PAGE = 500
# Edges moved per transaction.
MOVE_BATCH = 500
# A run stops here and leaves the rest to the next run.
RUN_TIME_LIMIT_S = 120.0
# A folded node is deleted only this long after it was taken off its key: longer than a record transaction that
# read its id before then can live, so that transaction's edge has landed and been moved.
MERGE_DELETE_GRACE_S = 3600
# Off until the merge's three-store contract tests have passed on real stores: the job deletes person nodes, and
# a sync leaves duplicate nodes per account when it does not run, which loses no record and grants nothing.
# And off until promoting a person to a user (``migrate_person_to_user``) first takes over the links of the people folded
# into them, on all three stores: a record that a save held at the merge keeps its link on the folded person until the next
# run, and once the promotion has deleted the person they were folded into, no run moves it.
PEOPLE_MERGE_ENABLED = False
_NEVER = float("inf")


@dataclass
class MergeRun:
    groups: int = 0
    folded: int = 0
    rekeyed: int = 0
    moved: int = 0
    deleted: int = 0
    # Folded people still stored when the run ended: in their grace, or with links a writer held. The next run takes them up.
    waiting: int = 0
    failed: int = 0
    blocked: int = 0
    complete: bool = True


class _Stopped(Exception):
    pass


def _age(row: dict[str, Any]) -> tuple[float, str]:
    created = row.get("createdAtTimestamp")
    return (created if isinstance(created, (int, float)) and not isinstance(created, bool) else _NEVER, str(row["id"]))


def _survivor(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    emailed = [r for r in rows if r.get("email")]
    holders = [r for r in rows if r.get("sourceKey") == key]
    # An emailed holder keeps the key it has: preferring an older emailed node would leave the key with a node that
    # can never be folded, and the group could never settle.
    for preferred in ([r for r in emailed if r in holders], emailed, holders, rows):
        if preferred:
            return min(preferred, key=_age)
    raise ValueError("an empty group")


async def _merge_group(
    graph: IGraphDBProvider, org_id: str, namespace: str, source_id: str, connector_ids: list[str], run: MergeRun,
    met_under: str, met: dict[str, Any],
) -> bool:
    """Whether the group was this connector's to handle: a group with legacy nodes under several connectors is
    handled when met under the first of them, so a run tries (and logs) it once. ``met`` is the person the page gave."""
    key = f"{namespace}:{source_id}"
    legacy = {legacy_source_key(cid, source_id): cid for cid in connector_ids}
    rows = await graph.get_people_by_source_keys(org_id, [key, *legacy])
    # PostgreSQL answers one person per key. A second holder of a key is folded when the page meets it, whichever connector it
    # is under. The page may be older than the last fold, so that person is read again.
    left_out = None if any(r["id"] == met["id"] for r in rows) else await _held(graph, org_id, str(met["id"]), legacy)
    if left_out:
        rows = [*rows, left_out]
    elif min((legacy[str(r.get("sourceKey"))] for r in rows if str(r.get("sourceKey")) in legacy), default=met_under) != met_under:
        return False
    if not rows:
        return True
    survivor = _survivor(rows, key)
    fold = [r for r in rows if r is not survivor and not r.get("email")]
    if not fold and survivor.get("sourceKey") == key:
        return True
    holder = next((r for r in rows if r.get("sourceKey") == key), None)
    done = await graph.mark_people_merged(
        org_id, str(survivor["id"]), [str(r["id"]) for r in fold], source_key=key,
        holder_id=str(holder["id"]) if holder else None,
    )
    if done is None or len(done.get("marked") or []) < len(fold):
        # A group can stay blocked for good (a no-email node that holds a grant), so the run counts it and the line is debug.
        run.blocked += 1
        log_event(logger, "people_merge.group_blocked", level=logging.DEBUG, namespace=namespace, person_id=str(survivor["id"]))
    if done is None:
        return True
    run.groups += bool(done.get("marked") or done.get("rekeyed"))
    run.folded += len(done.get("marked") or [])
    run.rekeyed += bool(done.get("rekeyed"))
    return True


async def _held(graph: IGraphDBProvider, org_id: str, person_id: str, legacy: dict[str, str]) -> dict[str, Any] | None:
    """The person as stored now, when still of the organization and under a legacy key."""
    doc = await graph.get_document(person_id, CollectionNames.PEOPLE.value, raise_on_error=True)
    return {**doc, "id": person_id} if doc and doc.get("orgId") == org_id and doc.get("sourceKey") in legacy else None


async def merge_namespace_people(
    graph: IGraphDBProvider, org_id: str, namespace: str, *, should_stop: Callable[[], bool] | None = None,
) -> MergeRun:
    """Fold the people of ``namespace`` in ``org_id``. A failed read of the org's connectors or of a page raises; a
    group that fails is logged once and the run goes on."""
    deadline = time.monotonic() + RUN_TIME_LIMIT_S
    run = MergeRun()

    def check() -> None:
        if time.monotonic() > deadline or (should_stop is not None and should_stop()):
            raise _Stopped

    try:
        check()
        apps = await graph.get_org_apps(org_id, active_only=False, raise_on_error=True) or []
        names = connectors_in(namespace)
        # An app stores its type as the connector factory names it ("Jira", "Confluence"), not as the enum value.
        connector_ids = sorted({str(a.get("_key") or a.get("id")) for a in apps if app_source(a.get("type")) in names})
        for cid in connector_ids:
            await _phase_one(graph, org_id, namespace, cid, connector_ids, run, check)
        await _phase_two(graph, org_id, run, check)
    except _Stopped:
        run.complete = False
    return run


async def _phase_one(
    graph: IGraphDBProvider, org_id: str, namespace: str, cid: str, connector_ids: list[str], run: MergeRun,
    check: Callable[[], None],
) -> None:
    prefix, after = f"{cid}:", ""
    while True:
        check()
        page = await graph.get_people_by_source_key_range(org_id, prefix, after_key=after, limit=MERGE_PAGE)
        for row in page:
            check()
            source_id = str(row.get("sourceKey") or "")[len(prefix):]
            if not source_id:
                continue
            try:
                await _merge_group(graph, org_id, namespace, source_id, connector_ids, run, cid, row)
            except Exception as exc:
                run.failed += 1
                error_class.log_failure(logger, "people_merge.group_failed", exc, include_error_text=False,
                                        namespace=namespace, person_id=str(row.get("id")))
        if len(page) < MERGE_PAGE:
            return
        after = str(page[-1]["sourceKey"])


async def _phase_two(graph: IGraphDBProvider, org_id: str, run: MergeRun, check: Callable[[], None]) -> None:
    after = ""
    while True:
        check()
        page = await graph.get_people_by_source_key_range(org_id, MERGED_KEY_PREFIX, after_key=after, limit=MERGE_PAGE)
        for row in page:
            check()
            try:
                await _drain(graph, org_id, row, run, check)
            except _Stopped:
                raise
            except Exception as exc:
                run.failed += 1
                error_class.log_failure(logger, "people_merge.group_failed", exc, include_error_text=False,
                                        person_id=str(row.get("id")))
        if len(page) < MERGE_PAGE:
            return
        after = str(page[-1]["sourceKey"])


async def _drain(graph: IGraphDBProvider, org_id: str, row: dict[str, Any], run: MergeRun, check: Callable[[], None]) -> None:
    person_id = str(row["id"])
    # The key names the survivor: "~merged:<survivor id>:<this id>".
    into = str(row.get("sourceKey") or "")[len(MERGED_KEY_PREFIX):-(len(person_id) + 1)]
    while True:
        check()
        moved = await graph.move_merged_person_relations(org_id, person_id, into, limit=MOVE_BATCH)
        if moved is None:
            log_event(logger, "people_merge.target_missing", person_id=person_id)
            return
        run.moved += moved
        if moved < MOVE_BATCH:
            break
    # Nothing writes a folded node after it is marked but a late display name, which only extends the grace.
    marked_at = row.get("updatedAtTimestamp")
    due = get_epoch_timestamp_in_ms() - MERGE_DELETE_GRACE_S * 1000
    gone = isinstance(marked_at, (int, float)) and marked_at <= due and bool(await graph.delete_merged_person(org_id, person_id))
    run.deleted += gone
    run.waiting += not gone


async def run_people_merge(
    connector: object, graph: IGraphDBProvider, org_id: str | None, *, should_stop: Callable[[], bool] | None = None,
) -> MergeRun | None:
    """The job after a sync run of ``connector``: None for a connector in no namespace. Never fails the sync: a
    failure is logged and the next run tries again."""
    if not PEOPLE_MERGE_ENABLED:
        return None
    namespace = identity_namespace(getattr(connector, "connector_name", None))
    if namespace is None or not org_id:
        return None
    try:
        run = await merge_namespace_people(graph, org_id, namespace, should_stop=should_stop)
    except Exception as exc:
        error_class.log_failure(logger, "people_merge.failed", exc, include_error_text=False, namespace=namespace)
        return None
    log_event(logger, "people_merge.run", namespace=namespace, groups=run.groups, folded=run.folded,
              rekeyed=run.rekeyed, moved=run.moved, deleted=run.deleted, waiting=run.waiting, failed=run.failed, blocked=run.blocked,
              complete=run.complete)
    return run
