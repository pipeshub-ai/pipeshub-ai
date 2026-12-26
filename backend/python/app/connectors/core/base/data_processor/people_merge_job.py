"""The people merge job: one person node per account in an identity namespace.

A connector in a namespace (``connectors/core/interfaces/connector/identity.py``) keys the people it names by the
namespace, so every connector in it finds one node per account. Nodes written before the connector joined the
namespace carry its own key (``"<connector id>:<source user id>"``), and a pod of an older build keeps writing such
keys during a rolling upgrade. This job folds every node of one account into one, stored under the namespace key.

It runs after every sync run of a connector in a namespace. It is idempotent and re-runnable: a group already
folded is skipped, and a node an older pod writes after a run is folded by the next one. People are grouped by
their source key only, never by name or email.

The survivor of a group is the node already under the namespace key, else the oldest (``createdAtTimestamp``,
then id), so every run picks the same one. ``IGraphDBProvider.merge_people`` folds only nodes whose sole edges
name them from records; a node that holds a grant, an app membership or a CRM edge is left as it is, so a merge
never moves access.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.connectors.core.interfaces.connector.identity import (
    connectors_in,
    identity_namespace,
)
from app.utils import error_class
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

# People read per page of a namespace.
MERGE_PAGE = 500
# A run stops here and leaves the rest to the next run.
RUN_TIME_LIMIT_S = 120.0
_NEVER = float("inf")


@dataclass(frozen=True)
class MergeRun:
    groups: int = 0
    folded: int = 0
    rekeyed: int = 0
    complete: bool = True


def _source_id(source_key: str, prefixes: list[str]) -> str | None:
    """The source user id under the longest prefix ``source_key`` starts with (an id may hold ``:``)."""
    for prefix in prefixes:
        if source_key.startswith(prefix):
            return source_key[len(prefix):] or None
    return None


def _survivor(rows: list[dict], key: str) -> dict:
    holder = [r for r in rows if r.get("sourceKey") == key]
    if holder:
        return min(holder, key=lambda r: str(r["id"]))
    return min(rows, key=lambda r: (r.get("createdAtTimestamp") if isinstance(r.get("createdAtTimestamp"), int)
                                    else _NEVER, str(r["id"])))


async def merge_namespace_people(
    graph: IGraphDBProvider, org_id: str, namespace: str, *, should_stop: Callable[[], bool] | None = None,
) -> MergeRun:
    """Fold the people of ``namespace`` in ``org_id``. A failed read or merge raises."""
    deadline = time.monotonic() + RUN_TIME_LIMIT_S
    apps = await graph.get_org_apps(org_id, active_only=False, raise_on_error=True) or []
    names = connectors_in(namespace)
    connector_ids = sorted({str(a.get("_key") or a.get("id")) for a in apps if str(a.get("type") or "") in names})
    # Longest first, so a connector id that is the start of another never claims its keys.
    prefixes = sorted([f"{namespace}:", *(f"{cid}:" for cid in connector_ids)], key=len, reverse=True)
    groups: dict[str, list[dict]] = {}
    after = ""
    while True:
        page = await graph.get_people_by_source_key_prefixes(org_id, prefixes, after_id=after, limit=MERGE_PAGE)
        for row in page:
            source_id = _source_id(str(row.get("sourceKey") or ""), prefixes)
            if source_id:
                groups.setdefault(source_id, []).append(row)
        if len(page) < MERGE_PAGE:
            break
        after = str(page[-1]["id"])
    folded = rekeyed = merged_groups = 0
    for source_id in sorted(groups):
        if time.monotonic() > deadline or (should_stop and should_stop()):
            return MergeRun(merged_groups, folded, rekeyed, complete=False)
        rows, key = groups[source_id], f"{namespace}:{source_id}"
        if len(rows) == 1 and rows[0].get("sourceKey") == key:
            continue
        survivor = _survivor(rows, key)
        done = await graph.merge_people(
            org_id, str(survivor["id"]), [str(r["id"]) for r in rows if r is not survivor], source_key=key,
        )
        # A group whose other nodes hold access stays as it is: it is asked again each run and changes nothing.
        moved = survivor.get("sourceKey") != key
        merged_groups += bool(done) or moved
        folded += len(done)
        rekeyed += moved
    return MergeRun(merged_groups, folded, rekeyed)


async def run_people_merge(
    connector: object, graph: IGraphDBProvider, org_id: str | None, *, should_stop: Callable[[], bool] | None = None,
) -> MergeRun | None:
    """The job after a sync run of ``connector``: None for a connector in no namespace. Never fails the sync: a
    failure is logged and the next run tries again."""
    namespace = identity_namespace(getattr(connector, "connector_name", None))
    if namespace is None or not org_id:
        return None
    try:
        run = await merge_namespace_people(graph, org_id, namespace, should_stop=should_stop)
    except Exception as exc:
        error_class.log_failure(logger, "people_merge.failed", exc, include_error_text=False, namespace=namespace)
        return None
    log_event(logger, "people_merge.run", namespace=namespace, groups=run.groups, folded=run.folded,
              rekeyed=run.rekeyed, complete=run.complete)
    return run
