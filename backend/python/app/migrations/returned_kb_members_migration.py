"""Removes the membership edges earlier returns of a restored user's collections left on the heir.

A deleted user's collections pass to an heir, who becomes their owner; a restore gives them back. The heir's
``userAppRelation`` edge used to stay, and it lets its holder read the whole collection. Only a collection's owner is
given that edge (shares are permission edges), so one held by someone who is neither its creator nor has a permission
edge of their own is such a leftover.
Idempotent; a failure leaves the flag unset, so the next startup tries again.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames, Connectors
from app.core.org_jobs import for_each_org, of_org
from app.services.graph_db.conditions import EdgeSpec
from app.services.principal_lifecycle.user_handover import drop_membership
from app.utils.time_conversion import get_epoch_timestamp_in_ms

if TYPE_CHECKING:
    import logging

    from app.config.configuration_service import ConfigurationService
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

MIGRATION_FLAG_KEY = "/migrations/returned_kb_members_v1"
_APPS = CollectionNames.APPS.value
_USERS = CollectionNames.USERS.value
_BATCH = 500


async def run_returned_kb_members_migration(
    graph: IGraphDBProvider, config_service: ConfigurationService, logger: logging.Logger,
) -> int:
    """Returns how many edges went."""
    flag = await config_service.get_config(MIGRATION_FLAG_KEY)
    if isinstance(flag, dict) and flag.get("done") is True:
        return 0
    removed = 0
    members = EdgeSpec(CollectionNames.USER_APP_RELATION.value, "in", _USERS)
    permitted = EdgeSpec(CollectionNames.PERMISSION.value, "in", _USERS)

    async def migrate_org(org_id: str) -> None:
        nonlocal removed
        kbs = of_org(await graph.get_nodes_by_filters(
            _APPS, {"type": Connectors.KNOWLEDGE_BASE.value}, raise_on_error=True,
        ), org_id)
        creators = {str(kb.get("_key") or kb.get("id")): kb.get("createdBy") for kb in kbs}
        ids = sorted(creators)
        people: dict[str, dict[str, Any]] = {}
        for start in range(0, len(ids), _BATCH):
            page = ids[start:start + _BATCH]
            found = await graph.edge_neighbors(_APPS, page, match=members)
            granted = await graph.edge_neighbors(_APPS, page, match=permitted)
            for kb_id, holders in found.items():
                for holder in set(holders) - set(granted.get(kb_id, [])):
                    key = holder.split("/", 1)[1]
                    if key not in people:
                        people[key] = await graph.get_document(key, _USERS, raise_on_error=True) or {}
                    # Without a creator, or a person to compare with, nothing says that the edge is a leftover.
                    if not creators[kb_id] or not people[key] or creators[kb_id] in (key, people[key].get("userId")):
                        continue
                    removed += await drop_membership(graph, key, kb_id)

    failed = await for_each_org(graph, "returned_kb_members_migration", migrate_org, logger, raise_on_error=True)
    if removed:
        logger.info("Returned collections: removed %d membership edge(s) of people who do not own them", removed)
    if failed:
        logger.error("Returned collection members migration failed for %d org(s); it runs again next startup", len(failed))
        return removed
    await config_service.update_config(
        MIGRATION_FLAG_KEY, lambda _current: {"done": True, "removed": removed, "timestamp": get_epoch_timestamp_in_ms()},
    )
    return removed
