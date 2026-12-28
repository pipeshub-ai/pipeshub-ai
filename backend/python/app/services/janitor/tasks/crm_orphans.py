"""``crmOrphans``: the people and accounts of a CRM connector that is gone.

Salesforce writes its contacts and leads as person nodes and its accounts as external organisations; the demo
connector writes accounts the same way. No node names its connector: the organisation links them (``contact``,
``lead``, ``prospect``, ``customer``), so the delete of the connector does not find them. What tells that they are
no longer used:

- A contact or lead: the organisation has no connector left that writes them (``CONTACT_WRITERS``). Two of them share a
  person by email, and the link does not say whose it is, so the people of the first one deleted stay until the second is.
- An account: the same, as those people belong to it and a sync does not write an unchanged contact's membership again.
  And no record group links it (``dealOf``): a connector writes a group and that link for each of its accounts, and both
  go with the connector.

Those that nothing else links are deleted. One that is still used (a document names the company, the person holds a
grant) stays, without its CRM links and the fields only a CRM writes, and with the date 0: a sync takes a contact of the
same date for unchanged, and would never write back what went. Entity points go with the entity index sweep.

Nodes from before they named their organisation (``old...``) come last, once no connector that writes them is left: no
index leads to them, so their walk reads past those of every organisation.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from app.config.constants.arangodb import CollectionNames, Connectors
from app.core.org_context import for_org
from app.services.graph_db.conditions import EQ, IS_NULL, IS_TRUE, Cond, EdgeSpec
from app.services.janitor.task import BatchResult
from app.services.janitor.tasks.orgs import advance, org_ids, position
from app.utils.error_class import log_failure
from app.utils.logging_fields import log_event

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.janitor.task import JanitorContext

PAGE_SIZE = 500
# Most organisations have no CRM link, which one lookup tells: a batch goes through this many of them.
STEPS_PER_BATCH = 100

# The connectors that write contacts and leads, and those that write accounts (a test finds a new one).
CONTACT_WRITERS = frozenset({Connectors.SALESFORCE.value})
ACCOUNT_WRITERS = frozenset({Connectors.SALESFORCE.value, Connectors.DEMO.value})

_ORGS = CollectionNames.ORGS.value
_PEOPLE = CollectionNames.PEOPLE.value
_MEMBER_OF = CollectionNames.MEMBER_OF.value


@dataclass(frozen=True)
class _Kind:
    collection: str
    links: tuple[str, ...]      # from the organisation to a node of this kind
    member_of: str              # the direction of a membership, seen from the node
    owner_field: str            # the organisation the node belongs to
    crm_fields: tuple[str, ...]
    kept_by: frozenset[str]     # while a connector of these types is left, none of them goes
    old: bool = False           # those without ``owner_field``


_CONTACTS = _Kind(_PEOPLE, (CollectionNames.CONTACT.value, CollectionNames.LEAD.value), "out", "orgId", ("phone",), CONTACT_WRITERS)
_ACCOUNTS = _Kind(
    _ORGS, (CollectionNames.PROSPECT.value, CollectionNames.CUSTOMER.value), "in", "parentOrgId",
    ("phone", "website", "industry", "ownershipType", "dunsId"), CONTACT_WRITERS,
)
KINDS = {
    "people": _CONTACTS, "accounts": _ACCOUNTS,
    "oldPeople": replace(_CONTACTS, old=True), "oldAccounts": replace(_ACCOUNTS, old=True, kept_by=ACCOUNT_WRITERS),
}


@dataclass
class Page:
    examined: int = 0
    deleted: int = 0          # would-delete in dry-run
    kept: int = 0             # still used by something else: only the CRM's part went
    next_key: str | None = None


async def sweep_page(
    graph: IGraphDBProvider, org_id: str, kind_name: str, after: str | None, *, limit: int = PAGE_SIZE, dry_run: bool = False,
) -> Page:
    """One keyset page over the organisation's people or accounts, for the organisation bound to the context. Raises when the store does."""
    kind = KINDS[kind_name]
    if not await graph.keys_with_edges(_ORGS, [org_id], match=[EdgeSpec(link, "out", kind.collection) for link in kind.links]):
        return Page()
    if kind.kept_by and await _has_connector(graph, org_id, kind.kept_by):
        return Page()
    external = [Cond("isExternal", IS_TRUE)] if kind.collection == _ORGS else []
    own = [Cond(kind.owner_field, IS_NULL) if kind.old else Cond(kind.owner_field, EQ, org_id), *external]
    rows = await graph.get_documents_paginated(
        kind.collection, limit=limit, sort_field="_key", after_key=after or "",
        # As a filter, the organisation is read by its index.
        filters=None if kind.old else {kind.owner_field: org_id}, conditions=own if kind.old else external,
        return_fields=["_key"], raise_on_error=True,
    )
    keys = [str(row["_key"]) for row in rows]
    page = Page(examined=len(keys), next_key=keys[-1] if len(keys) >= limit else None)

    linked_by: dict[str, set[str]] = {}
    for link in kind.links:
        found = await graph.edge_neighbors(kind.collection, keys, match=EdgeSpec(link, "in", _ORGS))
        for key, owners in found.items():
            linked_by.setdefault(key, set()).update(owners)
    me = f"{_ORGS}/{org_id}"
    unused = await _without_group(graph, kind, {key for key, owners in linked_by.items() if me in owners})
    # An old node without its organisation may be linked by another one too: that one's part stays.
    mine = {key for key in unused if linked_by[key] == {me}}
    crm = [*(EdgeSpec(link, "in", _ORGS) for link in kind.links), EdgeSpec(_MEMBER_OF, kind.member_of)]
    if dry_run:
        held = await graph.keys_with_edges(kind.collection, sorted(mine), ignore=crm)
        page.deleted, page.kept = len(mine - held), len(unused) - len(mine - held)
        return page
    deleted = set(await graph.delete_nodes_if(
        kind.collection, sorted(mine), conditions=own, unless_edges=[EdgeSpec()], ignore_edges=crm,
    )) if mine else set()
    # Again: a connector may have synced one of them since.
    kept = await _without_group(graph, kind, unused - deleted)
    page.deleted, page.kept = len(deleted), len(kept)
    if stripped := sorted(kept & mine):
        await graph.update_nodes_if(kind.collection, {key: {**dict.fromkeys(kind.crm_fields), "updatedAtTimestamp": 0} for key in stripped}, own)
        _, failed = await graph.delete_edges_of_nodes([f"{kind.collection}/{key}" for key in stripped], [_MEMBER_OF])
        if failed:
            raise RuntimeError(f"memberships of {len(stripped)} {kind_name} not removed")
    if kept:
        # Last: without the organisation's link no later run would find what is left of a node.
        pairs = [
            {"from_id": org_id, "from_collection": _ORGS, "to_id": key, "to_collection": kind.collection} for key in sorted(kept)
        ]
        for link in kind.links:
            await graph.batch_delete_edges(pairs, link)
    return page


async def _without_group(graph: IGraphDBProvider, kind: _Kind, keys: set[str]) -> set[str]:
    """``keys`` without the accounts a connector still syncs; people have no such link."""
    if kind.collection != _ORGS or not keys:
        return keys
    return keys - await graph.keys_with_edges(_ORGS, sorted(keys), match=[EdgeSpec(CollectionNames.DEAL_OF.value, "in")])


async def _has_connector(graph: IGraphDBProvider, org_id: str, types: frozenset[str]) -> bool:
    """Whether the organisation has a connector of one of ``types``, turned off or being deleted included. Asked both
    ways: one whose link to the organisation is missing would lose its people."""
    apps = [
        *await graph.get_org_apps(org_id, active_only=False, raise_on_error=True),
        *await graph.get_nodes_by_filters(
            CollectionNames.APPS.value, {"orgId": org_id}, return_fields=["_key", "type"], raise_on_error=True,
        ),
    ]
    return any(str(app.get("type") or "").upper() in types for app in apps)


class CrmOrphansTask:
    name = "crmOrphans"
    interval_seconds = 6 * 3600.0
    leased = True
    default_enabled = True
    default_dry_run = False
    setting_keys: tuple[str, ...] = ()

    def __init__(self, *, page_size: int = PAGE_SIZE) -> None:
        self.page_size = page_size

    async def run_batch(self, ctx: JanitorContext) -> BatchResult:
        """Organisations in turn, up to one page with something in it; the cursor is ``{org, phase, after}``."""
        graph = ctx.graph_provider
        if graph is None:
            raise RuntimeError("the graph provider is not ready")
        orgs, phases = await org_ids(graph), tuple(KINDS)
        result = BatchResult(cursor={})
        at = position(ctx.cursor, orgs, phases)
        for _ in range(STEPS_PER_BATCH):
            if at is None:
                return result
            org_id, phase, after = at
            page = Page()
            try:
                with for_org(org_id, job=f"janitor.{self.name}"):
                    page = await sweep_page(graph, org_id, phase, after, limit=self.page_size, dry_run=ctx.dry_run)
            except Exception as exc:
                # The others keep their turn, and this one has its next in the walk that starts after this one. The batch
                # ends: during an outage the next one fails on its first read, and the runner waits.
                result.failed = 1
                log_failure(ctx.logger, "janitor.crm_orphans.failed", exc, include_error_text=False, org_id=org_id, phase=phase)
            if page.deleted or page.kept:
                log_event(ctx.logger, "janitor.crm_orphans.removed", org_id=org_id, phase=phase, deleted=page.deleted,
                          kept_without_crm_part=page.kept, dry_run=ctx.dry_run)
            result.processed += page.examined
            result.deleted += page.deleted
            result.skipped += page.kept
            cursor = advance(orgs, phases, org_id, phase, page.next_key, page_full=page.next_key is not None)
            result.cursor, result.more = cursor or {}, cursor is not None
            if page.examined or result.failed or cursor is None:
                return result
            at = position(cursor, orgs, phases)
        return result


__all__ = ["ACCOUNT_WRITERS", "CONTACT_WRITERS", "KINDS", "CrmOrphansTask", "Page", "sweep_page"]
