"""CRM accounts for the demo, written the way the Salesforce connector writes them.

``SalesforceConnector._sync_accounts`` makes each account an external
organisation of the organisation the demo is synced into (``parentOrgId``),
files the account's deals and cases in a record group named after it, and
links that group to the account with ``dealOf`` and the organisation to it
with ``prospect``.
``record_organizations`` follows ``dealOf`` to give each deal and case its
``FOR_ACCOUNT`` edge, so the demo's accounts must exist in exactly that shape.

An account keeps the organisation node it already has. That is the node this
connector wrote on an earlier sync, found by the key it gives it (``owned_key``),
or one that extraction made from documents naming the company first. An
organisation of the same name that anything else wrote, a Salesforce connector
for one, is somebody else's: it is neither updated nor stripped of its edges,
and the demo's account gets an organisation of its own beside it.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from app.config.constants.arangodb import CollectionNames
from app.models.entities import Org
from app.modules.entity_resolution.organizations import extracted_organization_id

if TYPE_CHECKING:
    from collections.abc import Mapping

    from app.connectors.core.base.data_store.data_store import DataStoreProvider
    from app.models.entities import RecordGroup


# Fixed, so the same fixture organisation of the same connector instance has the same key on every sync.
_KEY_NAMESPACE = uuid.UUID("3f1c1d3a-5b0e-4d63-9a4e-6f0a4f6a1d2b")


def owned_key(connector_id: str, fixture_org_id: str) -> str:
    """The key of the organisation this connector instance writes for a fixture organisation.

    An organisation node has no field to say who wrote it, so ownership is in the key:
    only a node under this key is the connector's to rewrite."""
    return str(uuid.uuid5(_KEY_NAMESPACE, f"{connector_id}:{fixture_org_id}"))


def _row_key(row: dict) -> str | None:
    return row.get("id", row.get("_key"))


def _settle_key(connector_id: str, organization: Mapping[str, Any], org_rows: list[dict], org_id: str) -> str | None:
    """The key of the existing organisation this account may rewrite, or ``None`` for a new one."""
    keys = {_row_key(row) for row in org_rows if row.get("parentOrgId") == org_id}
    own = owned_key(connector_id, organization["id"])
    if own in keys:
        return own
    extracted = extracted_organization_id(org_id, organization["name"])
    return extracted if extracted in keys else None


async def sync_accounts(
    store: DataStoreProvider,
    org_id: str,
    connector_id: str,
    accounts: list[tuple[RecordGroup, Mapping[str, Any]]],
    now: int,
) -> dict[str, str]:
    """Upsert each (account record group, fixture organisation) pair and its
    ``dealOf`` and ``prospect`` edges. The record groups must already be
    stored. Returns the organisation key by fixture organisation id."""
    if not accounts:
        return {}
    keys: dict[str, str] = {}
    async with store.transaction() as tx:
        # A failed read must stop the sync: read as empty, it would give every account a second organisation.
        rows = await tx.get_all_orgs(is_external=True, raise_on_error=True) or []
        orgs: list[Org] = []
        for group, organization in accounts:
            key = _settle_key(connector_id, organization, rows, org_id)
            if key is not None:
                await tx.delete_edges_to(
                    to_id=key, to_collection=CollectionNames.ORGS.value, collection=CollectionNames.PROSPECT.value,
                )
                await tx.delete_edges_from(group.id, CollectionNames.RECORD_GROUPS.value, CollectionNames.DEAL_OF.value)
            org = Org(
                id=key or owned_key(connector_id, organization["id"]),
                name=organization["name"],
                is_external=True,
                parent_org_id=org_id,
                website=f"https://{organization['domain']}" if organization.get("domain") else None,
                source_created_at=now,
                source_updated_at=now,
            )
            orgs.append(org)
            keys[organization["id"]] = org.id
        await tx.batch_upsert_orgs([org.to_arango_org() for org in orgs])
        stamps = {"createdAtTimestamp": now, "updatedAtTimestamp": now}
        await tx.batch_create_edges(
            [
                {"from_id": group.id, "from_collection": CollectionNames.RECORD_GROUPS.value,
                 "to_id": keys[organization["id"]], "to_collection": CollectionNames.ORGS.value, **stamps}
                for group, organization in accounts
            ],
            collection=CollectionNames.DEAL_OF.value,
        )
        await tx.batch_create_edges(
            [
                {"from_id": org_id, "from_collection": CollectionNames.ORGS.value,
                 "to_id": org.id, "to_collection": CollectionNames.ORGS.value, "startTime": now, **stamps}
                for org in orgs
            ],
            collection=CollectionNames.PROSPECT.value,
        )
    return keys
