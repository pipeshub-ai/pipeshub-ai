"""Link named-entity organisations to structured external organisations (``sameAs``).

Links connect a live, unmerged ``namedEntities`` node (``kind == "organization"``)
to an external ``organizations`` node (``isExternal == true``, ``parentOrgId == org_id``)
that shares an ``organization_key`` from the entity's name or learned aliases.
Read-time visibility still follows readable mentioning records; ``sameAs`` never
grants access to an entity or organisation on its own.
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.modules.entity_resolution.organizations import organization_key
from app.modules.named_entities.domain.kinds import EntityKind
from app.modules.named_entities.graph_ops import NamedEntityStateChangedError
from app.modules.named_entities.graph_writer import learned_aliases
from app.modules.named_entities.write_retry import retry_named_entity_write

if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence

    from app.modules.named_entities.resolution import ResolvedEntity
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

logger = logging.getLogger(__name__)

_MIN_ORG_KEY_CHARS = 2
_DEFAULT_PAGE_SIZE = 200
_NODE_FIELDS = ["id", "orgId", "kind", "name", "aliases", "mergedInto"]


@dataclass(frozen=True)
class OrgLinkResult:
    """Summary of an org-linking reconciliation pass."""

    entities_checked: int = 0
    links_written: int = 0
    dry_run: bool = False
    planned_links: tuple[dict[str, str], ...] = field(default_factory=tuple)


def entity_organization_keys(name: str, aliases: Sequence[str] = ()) -> list[str]:
    """Return ordered, deduplicated ``organization_key`` values for *name* and *aliases*."""
    keys: list[str] = []
    seen: set[str] = set()
    for raw in (name, *aliases):
        if not raw:
            continue
        key = organization_key(str(raw))
        if key and len(key) >= _MIN_ORG_KEY_CHARS and key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


def _build_links_for_entities(
    items: Sequence[tuple[str, str, Sequence[str]]],
    orgs: Sequence[dict[str, Any]],
) -> list[dict[str, str]]:
    """Pair ``(entity_id, name, aliases)`` rows against external organisation docs."""
    by_norm: dict[str, list[dict[str, Any]]] = {}
    for org in orgs:
        norm = str(org.get("normalizedName") or "").strip()
        oid = str(org.get("id") or org.get("_key") or "").strip()
        if norm and oid:
            by_norm.setdefault(norm, []).append({"id": oid, "normalizedName": norm})

    links: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entity_id, name, aliases in items:
        if not entity_id:
            continue
        primary_key = organization_key(name) if name else ""
        for norm in entity_organization_keys(name, aliases):
            source = "normalized_name" if norm == primary_key else "alias_normalized_name"
            for org in by_norm.get(norm, ()):
                oid = org["id"]
                if (entity_id, oid) in seen:
                    continue
                seen.add((entity_id, oid))
                links.append({
                    "entityId": entity_id,
                    "organizationId": oid,
                    "normalizedName": norm,
                    "linkSource": source,
                })
    return links


async def _await_if_awaitable(value: object) -> Any:  # noqa: ANN401
    if inspect.isawaitable(value):
        return await value
    return value


async def link_resolved_organizations(
    graph_provider: IGraphDBProvider,
    org_id: str,
    resolved: Sequence[ResolvedEntity],
    *,
    logger_: logging.Logger | None = None,
) -> int:
    """Write-time best-effort ``sameAs`` linking for resolved organisation entities.

    Failures are logged with non-PII scalars and ignored so ingestion stays
    resilient; periodic reconciliation catches up on missed links.
    """
    log = logger_ or logger
    org_items: list[tuple[str, str, Sequence[str]]] = []
    all_keys: list[str] = []
    seen_keys: set[str] = set()
    for item in resolved:
        if item.entity.kind is not EntityKind.ORGANIZATION or not item.graph_key:
            continue
        alias_displays, _ = learned_aliases(item.entity)
        keys = entity_organization_keys(item.entity.display_name, alias_displays)
        if not keys:
            continue
        org_items.append((item.graph_key, item.entity.display_name, alias_displays))
        for key in keys:
            if key not in seen_keys:
                seen_keys.add(key)
                all_keys.append(key)
    if not org_id or not org_items or not all_keys:
        return 0

    try:
        find_fn = getattr(graph_provider, "find_organizations", None)
        sync_fn = getattr(graph_provider, "sync_named_entity_org_links", None)
        if not callable(find_fn) or not callable(sync_fn):
            return 0
        get_nodes = getattr(graph_provider, "get_nodes_by_field_in", None)
        snapshot: dict[str, tuple[str, tuple[str, ...]]] = {}
        if inspect.iscoroutinefunction(get_nodes):
            live_rows = await get_nodes(
                CollectionNames.NAMED_ENTITIES.value,
                "id",
                [eid for eid, _, _ in org_items],
                return_fields=_NODE_FIELDS,
                raise_on_error=True,
            )
            if isinstance(live_rows, list) and live_rows:
                live_items, _, live_keys, snapshot = _prepare_org_link_batch(org_id, live_rows)
                if not live_items:
                    return 0
                org_items = live_items
                all_keys = live_keys
        if not snapshot:
            snapshot = {eid: (name, tuple(str(a) for a in aliases if a)) for eid, name, aliases in org_items}
        orgs = await _await_if_awaitable(find_fn(org_id, all_keys))
        if not isinstance(orgs, list) or not orgs:
            return 0
        links = _build_links_for_entities(org_items, orgs)
        if not links:
            return 0
        expected_states = {
            eid: {"name": name, "aliases": list(aliases)}
            for eid, (name, aliases) in snapshot.items()
        }
        sync_links: list[dict[str, Any]] = [
            {
                **link,
                "expectedName": snapshot[link["entityId"]][0],
                "expectedAliases": list(snapshot[link["entityId"]][1]),
            }
            if link["entityId"] in snapshot
            else dict(link)
            for link in links
        ]
        sync_params = inspect.signature(sync_fn).parameters
        accepts_expected = (
            "expected_entity_states" in sync_params
            or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sync_params.values())
        )
        sync_kwargs: dict[str, Any] = (
            {"prune_entity_ids": None, "expected_entity_states": expected_states}
            if accepts_expected
            else {"prune_entity_ids": None}
        )
        if hasattr(graph_provider, "is_named_entity_write_retryable"):
            written = await retry_named_entity_write(
                graph_provider,
                lambda: _await_if_awaitable(sync_fn(org_id, sync_links, **sync_kwargs)),
            )
        else:
            written = await _await_if_awaitable(sync_fn(org_id, sync_links, **sync_kwargs))
        return int(written or 0)
    except Exception as exc:
        log.warning(
            "named_entities.org_link.write_failed org=%s candidates=%d error=%s",
            org_id, len(org_items), type(exc).__name__,
        )
        return 0


def _prepare_org_link_batch(
    org_id: str,
    entities: Iterable[dict[str, Any]],
) -> tuple[
    list[tuple[str, str, Sequence[str]]],
    list[str],
    list[str],
    dict[str, tuple[str, tuple[str, ...]]],
]:
    org_items: list[tuple[str, str, Sequence[str]]] = []
    entity_ids: list[str] = []
    all_keys: list[str] = []
    seen_keys: set[str] = set()
    snapshot: dict[str, tuple[str, tuple[str, ...]]] = {}
    for row in entities:
        eid = str(row.get("id") or row.get("_key") or "").strip()
        kind = str(row.get("kind") or "")
        row_org = row.get("orgId")
        if (
            not eid
            or kind != EntityKind.ORGANIZATION.value
            or (row_org is not None and row_org != org_id)
            or row.get("mergedInto")
        ):
            continue
        name = str(row.get("name") or "")
        aliases = [str(a) for a in row.get("aliases") or [] if a]
        if eid not in snapshot:
            entity_ids.append(eid)
        snapshot[eid] = (name, tuple(aliases))
        keys = entity_organization_keys(name, aliases)
        if keys:
            org_items.append((eid, name, aliases))
            for key in keys:
                if key not in seen_keys:
                    seen_keys.add(key)
                    all_keys.append(key)
    return org_items, entity_ids, all_keys, snapshot


async def reconcile_org_links_for_entities(
    graph_provider: IGraphDBProvider,
    org_id: str,
    entities: Iterable[dict[str, Any]],
    *,
    dry_run: bool = False,
) -> OrgLinkResult:
    """Reconcile and prune ``sameAs`` edges for an explicit batch of entity rows."""
    org_items, entity_ids, all_keys, snapshot = _prepare_org_link_batch(org_id, entities)
    if not org_id or not entity_ids:
        return OrgLinkResult(dry_run=dry_run)

    orgs = await graph_provider.find_organizations(org_id, all_keys) if all_keys else []
    links = _build_links_for_entities(org_items, orgs or [])
    if dry_run:
        return OrgLinkResult(
            entities_checked=len(entity_ids),
            links_written=len(links),
            dry_run=True,
            planned_links=tuple(links),
        )

    get_nodes = getattr(graph_provider, "get_nodes_by_field_in", None)
    written = 0
    for attempt in range(3):
        if inspect.iscoroutinefunction(get_nodes):
            fresh_rows = await get_nodes(
                CollectionNames.NAMED_ENTITIES.value,
                "id",
                list(entity_ids),
                return_fields=_NODE_FIELDS,
                raise_on_error=True,
            )
            live_items, live_ids, live_keys, live_snapshot = _prepare_org_link_batch(org_id, fresh_rows or [])
            if live_snapshot != snapshot:
                if attempt == 2:
                    raise RuntimeError("named entities changed concurrently before org-link pruning")
                org_items, entity_ids, all_keys, snapshot = live_items, live_ids, live_keys, live_snapshot
                if not entity_ids:
                    return OrgLinkResult(dry_run=False)
                orgs = await graph_provider.find_organizations(org_id, all_keys) if all_keys else []
                links = _build_links_for_entities(org_items, orgs or [])
                continue

        expected_states = {
            eid: {"name": name, "aliases": list(aliases)}
            for eid, (name, aliases) in snapshot.items()
        }
        sync_links: list[dict[str, Any]] = [
            {
                **link,
                "expectedName": snapshot[link["entityId"]][0],
                "expectedAliases": list(snapshot[link["entityId"]][1]),
            }
            if link["entityId"] in snapshot
            else dict(link)
            for link in links
        ]
        try:
            written = await retry_named_entity_write(
                graph_provider,
                lambda sl=sync_links, pe=list(entity_ids), es=expected_states: graph_provider.sync_named_entity_org_links(
                    org_id, sl, prune_entity_ids=pe, expected_entity_states=es,
                ),
            )
            break
        except NamedEntityStateChangedError:
            if attempt == 2 or not inspect.iscoroutinefunction(get_nodes):
                raise RuntimeError("named entities changed concurrently before org-link pruning") from None
            fresh_rows = await get_nodes(
                CollectionNames.NAMED_ENTITIES.value,
                "id",
                list(entity_ids),
                return_fields=_NODE_FIELDS,
                raise_on_error=True,
            )
            org_items, entity_ids, all_keys, snapshot = _prepare_org_link_batch(org_id, fresh_rows or [])
            if not entity_ids:
                return OrgLinkResult(dry_run=False)
            orgs = await graph_provider.find_organizations(org_id, all_keys) if all_keys else []
            links = _build_links_for_entities(org_items, orgs or [])

    return OrgLinkResult(
        entities_checked=len(entity_ids),
        links_written=int(written or 0),
        dry_run=False,
    )


async def reconcile_named_entity_org_links(
    graph_provider: IGraphDBProvider,
    org_id: str,
    *,
    page_size: int = _DEFAULT_PAGE_SIZE,
    dry_run: bool = False,
    entity_ids: Sequence[str] | None = None,
    logger_: logging.Logger | None = None,
) -> OrgLinkResult:
    """Reconcile ``sameAs`` links across all live organisation named entities of *org_id*."""
    log = logger_ or logger
    if not org_id:
        return OrgLinkResult(dry_run=dry_run)

    if entity_ids is not None:
        ids = [str(eid) for eid in dict.fromkeys(entity_ids) if eid]
        rows = (
            await graph_provider.get_nodes_by_field_in(
                CollectionNames.NAMED_ENTITIES.value,
                "id",
                ids,
                return_fields=_NODE_FIELDS,
                raise_on_error=True,
            )
            if ids
            else []
        )
        return await reconcile_org_links_for_entities(graph_provider, org_id, rows, dry_run=dry_run)

    checked = 0
    written = 0
    planned: list[dict[str, str]] = []
    after: str | None = None
    step = max(1, min(int(page_size), 1000))
    while True:
        rows = await graph_provider.page_named_entities_for_consolidation(
            org_id, [EntityKind.ORGANIZATION.value], step, after_key=after,
        )
        if not rows:
            break
        batch = await reconcile_org_links_for_entities(graph_provider, org_id, rows, dry_run=dry_run)
        checked += batch.entities_checked
        written += batch.links_written
        if dry_run and batch.planned_links:
            planned.extend(batch.planned_links)
        if len(rows) < step:
            break
        after = str(rows[-1].get("id") or "")
        if not after:
            break

    log.info(
        "named_entities.org_link.reconciled org=%s checked=%d links=%d dry_run=%s",
        org_id, checked, written, dry_run,
    )
    return OrgLinkResult(
        entities_checked=checked,
        links_written=written,
        dry_run=dry_run,
        planned_links=tuple(planned),
    )
