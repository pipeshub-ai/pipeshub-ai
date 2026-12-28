"""
ArangoDB Test Provider

Extended ArangoHTTPProvider for integration tests with additional test-specific methods using AQL.
Collection and edge names come from backend ``CollectionNames`` (single source of truth).
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.config.constants.arangodb import HIERARCHY_RELATION_TYPES, CollectionNames
from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import Connectors
from app.models.entities import AppMetadata, AppRole, Record
from app.services.graph_db.common.record_visibility import RecordVisibility, aql_record_visibility
from app.services.graph_db.arango.arango_http_provider import (
    EDGE_COLLECTIONS,
    NODE_COLLECTIONS,
    ArangoHTTPProvider,
)

logger = logging.getLogger("test-graph-provider")


def _relation_collection(relation_type: str) -> str:
    """Hierarchy is in nodeRelations; every other relation type is a link."""
    if relation_type in HIERARCHY_RELATION_TYPES:
        return CollectionNames.NODE_RELATIONS.value
    return CollectionNames.RECORD_LINKS.value


def _listed(var: str, *, include_trashed: bool) -> str:
    """The AQL condition for the records a helper returns: live ones, or the trash as well when asked."""
    return aql_record_visibility(var, RecordVisibility.ALL if include_trashed else RecordVisibility.LIVE)


def _app_role_from_arango(doc: dict, connector_id: str) -> AppRole:
    """Build an :class:`AppRole` from a ``roles`` document (inverse of ``to_arango_base_role``)."""
    conn_name = doc.get("connectorName")
    try:
        app_name = Connectors(conn_name) if conn_name else Connectors.JIRA
    except ValueError:
        app_name = Connectors.JIRA
    return AppRole(
        id=str(doc.get("_key") or doc.get("id") or ""),
        org_id=doc.get("orgId", "") or "",
        app_name=app_name,
        connector_id=doc.get("connectorId", connector_id),
        source_role_id=doc.get("externalRoleId", "") or "",
        name=doc.get("name", "") or "",
        created_at=doc.get("createdAtTimestamp", 0) or 0,
        updated_at=doc.get("updatedAtTimestamp", 0) or 0,
        source_created_at=doc.get("sourceCreatedAtTimestamp"),
        source_updated_at=doc.get("sourceLastModifiedTimestamp"),
    )


class TestArangoHTTPProvider(ArangoHTTPProvider):
    """
    Extended ArangoDB HTTP provider for integration tests.

    Inherits all methods from ArangoHTTPProvider (get_document, batch_upsert_records, etc.)
    and adds test-specific helper methods for assertions and queries using AQL.

    Usage:
        provider = TestArangoHTTPProvider(config_service)
        await provider.connect()

        count = await provider.count_records("connector-id")
        await provider.assert_min_records("connector-id", 5)
    """

    def __init__(
        self, 
        config_service: ConfigurationService,
        custom_logger: logging.Logger | None = None
    ) -> None:
        super().__init__(logger=custom_logger or logger, config_service=config_service)

    # connect() / disconnect() inherited: env-based connect when ``config_service`` is None (see backend).

    # =========================================================================
    # Test Helper Methods - Counts
    # =========================================================================

    async def count_records(
        self, connector_id: str, *, scoped: bool = False, include_trashed: bool = False,
    ) -> int:
        """Return the number of live Record documents for a connector.

        A record a sync removed stays in the graph, marked and hidden, until the trash is purged,
        so it is not counted here (nor returned by the lookups below) unless ``include_trashed``
        asks for it, as a check that nothing at all is left must.

        With ``scoped=True`` only records with a live ``BELONGS_TO`` → RecordGroup edge are
        counted (not ``IS_OF_TYPE``): a full sync wipes and recreates sync edges but leaves
        nodes and ``IS_OF_TYPE`` intact, so records for a project that left the filter scope
        keep ``IS_OF_TYPE`` yet lose ``BELONGS_TO``. This does *not* exclude placeholder stubs —
        connectors that anchor stubs to a RecordGroup (e.g. Linear) leave them with a live
        ``BELONGS_TO``; use :meth:`get_placeholder_records` to isolate those.
        Default (``False``) counts every live record for the connector — required by suites
        whose records have no RecordGroup (e.g. standalone KB uploads).
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        listed = _listed("r", include_trashed=include_trashed)
        if scoped:
            query = f"""
                FOR r IN {CollectionNames.RECORDS.value}
                    FILTER r.connectorId == @cid AND {listed}
                    FILTER LENGTH(
                        FOR v IN OUTBOUND r {CollectionNames.BELONGS_TO.value}
                            FILTER IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', v)
                            LIMIT 1
                            RETURN 1
                    ) > 0
                    RETURN 1
            """
        else:
            query = f"FOR r IN {CollectionNames.RECORDS.value} FILTER r.connectorId == @cid AND {listed} RETURN 1"
        result = await self.http_client.execute_aql(query, {"cid": connector_id})
        return len(result) if result else 0

    async def count_record_groups(self, connector_id: str, *, scoped: bool = False) -> int:
        """Return the number of RecordGroup documents for a connector.

        With ``scoped=True`` only RecordGroups with a live ``BELONGS_TO`` → App edge are counted
        (same full-sync-wipe reasoning as :meth:`count_records`), so a RecordGroup that left the
        filter scope is not counted. Default counts every RecordGroup for the connector.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        if scoped:
            query = f"""
                FOR g IN {CollectionNames.RECORD_GROUPS.value}
                    FILTER g.connectorId == @cid
                    FILTER LENGTH(
                        FOR v IN OUTBOUND g {CollectionNames.BELONGS_TO.value}
                            FILTER IS_SAME_COLLECTION('{CollectionNames.APPS.value}', v)
                            LIMIT 1
                            RETURN 1
                    ) > 0
                    RETURN 1
            """
        else:
            query = f"FOR g IN {CollectionNames.RECORD_GROUPS.value} FILTER g.connectorId == @cid RETURN 1"
        result = await self.http_client.execute_aql(query, {"cid": connector_id})
        return len(result) if result else 0

    async def fetch_record_group_names(
        self, connector_id: str, group_type: str | None = None, *, live_only: bool = False,
    ) -> List[str]:
        """Names of a connector's RecordGroups, optionally of one type.

        See the Neo4j provider for why a test wants group names rather than a
        substring search over record names.

        With ``live_only=True`` a group is left out once the source no longer has it: one a full
        sync unlinked from the App, or one kept only for its records in the trash
        (``isDeletedAtSource``) until the purge.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        bind: Dict[str, Any] = {"cid": connector_id}
        type_filter = ""
        if group_type:
            type_filter = "FILTER g.groupType == @gtype"
            bind["gtype"] = group_type
        if live_only:
            type_filter += f"""
                FILTER g.isDeletedAtSource != true
                FILTER LENGTH(
                    FOR v IN OUTBOUND g {CollectionNames.BELONGS_TO.value}
                        FILTER IS_SAME_COLLECTION('{CollectionNames.APPS.value}', v)
                        LIMIT 1
                        RETURN 1
                ) > 0"""
        query = f"""
            FOR g IN {CollectionNames.RECORD_GROUPS.value}
                FILTER g.connectorId == @cid
                {type_filter}
                RETURN g.name != null ? g.name : g.groupName
        """
        rows = await self.http_client.execute_aql(query, bind)
        return [str(name) for name in (rows or []) if name]

    async def count_user_groups(self, connector_id: str) -> int:
        """Count user-group documents for this connector (Jira site ``groups`` collection)."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"FOR g IN {CollectionNames.GROUPS.value} FILTER g.connectorId == @cid RETURN 1"
        result = await self.http_client.execute_aql(query, {"cid": connector_id})
        return len(result) if result else 0

    async def count_user_groups_with_email_ids(self, connector_id: str) -> int:
        """Count user-group documents whose ``externalGroupId`` is an email address: the
        directory's own groups, leaving out groups a connector makes itself (Drive's audience
        groups, ``workspace-members`` and ``domain-members:<domain>``, whose ids have no ``@``)."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = (
            f"FOR g IN {CollectionNames.GROUPS.value} "
            "FILTER g.connectorId == @cid AND CONTAINS(g.externalGroupId, '@') RETURN 1"
        )
        result = await self.http_client.execute_aql(query, {"cid": connector_id})
        return len(result) if result else 0

    async def count_record_group_edges(self, connector_id: str) -> int:
        """Count Record -> RecordGroup BELONGS_TO edges."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid
                FOR v, e IN OUTBOUND r {CollectionNames.BELONGS_TO.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', v)
                    RETURN 1
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id})
        return len(result) if result else 0

    async def count_group_hierarchy_edges(self, connector_id: str) -> int:
        """Count RecordGroup -> RecordGroup BELONGS_TO edges."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR g IN {CollectionNames.RECORD_GROUPS.value}
                FILTER g.connectorId == @cid
                FOR v, e IN OUTBOUND g {CollectionNames.BELONGS_TO.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', v)
                    RETURN 1
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id})
        return len(result) if result else 0

    async def count_parent_child_edges(self, connector_id: str) -> int:
        """Count parent/child edges between records (nodeRelations with relationshipType PARENT_CHILD).

        A record group holds its top-level records through the same edge; those
        are not counted.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR e IN {CollectionNames.NODE_RELATIONS.value}
                FILTER e.relationshipType == 'PARENT_CHILD'
                FILTER NOT IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', e._from)
                LET from_doc = DOCUMENT(e._from)
                LET to_doc = DOCUMENT(e._to)
                FILTER from_doc.connectorId == @cid AND to_doc.connectorId == @cid
                RETURN 1
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id})
        return len(result) if result else 0

    async def count_permission_edges(self, connector_id: str) -> int:
        """Count permission-related edges touching Records for a connector."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")

        inherit_query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid
                FOR v, e IN OUTBOUND r {CollectionNames.INHERIT_PERMISSIONS.value}
                    RETURN 1
        """
        inherit_result = await self.http_client.execute_aql(inherit_query, {"cid": connector_id})
        inherit = len(inherit_result) if inherit_result else 0

        direct_query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid
                FOR v, e IN INBOUND r {CollectionNames.PERMISSION.value}
                    RETURN 1
        """
        direct_result = await self.http_client.execute_aql(direct_query, {"cid": connector_id})
        direct = len(direct_result) if direct_result else 0

        return inherit + direct

    async def count_user_to_group_permission_edges(
        self, connector_id: str, group_external_id: Optional[str] = None,
    ) -> int:
        """Count users linked to this connector's groups via PERMISSION (membership).

        If ``group_external_id`` is set, only PERMISSION edges to that Group
        document (``externalGroupId``) are counted.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        if group_external_id is None:
            query = f"""
                FOR e IN {CollectionNames.PERMISSION.value}
                    LET to_doc = DOCUMENT(e._to)
                    LET from_doc = DOCUMENT(e._from)
                    FILTER to_doc != null AND from_doc != null
                    FILTER to_doc.connectorId == @cid
                    FILTER IS_SAME_COLLECTION('{CollectionNames.GROUPS.value}', to_doc)
                    FILTER IS_SAME_COLLECTION('{CollectionNames.USERS.value}', from_doc)
                    RETURN 1
            """
            bind_vars: Dict[str, Any] = {"cid": connector_id}
        else:
            query = f"""
                FOR e IN {CollectionNames.PERMISSION.value}
                    LET to_doc = DOCUMENT(e._to)
                    LET from_doc = DOCUMENT(e._from)
                    FILTER to_doc != null AND from_doc != null
                    FILTER to_doc.connectorId == @cid
                    FILTER to_doc.externalGroupId == @gid
                    FILTER IS_SAME_COLLECTION('{CollectionNames.GROUPS.value}', to_doc)
                    FILTER IS_SAME_COLLECTION('{CollectionNames.USERS.value}', from_doc)
                    RETURN 1
            """
            bind_vars = {"cid": connector_id, "gid": str(group_external_id)}
        result = await self.http_client.execute_aql(query, bind_vars)
        return len(result) if result else 0

    async def count_user_to_role_permission_edges(
        self, connector_id: str, role_external_id: Optional[str] = None,
    ) -> int:
        """Count users linked to this connector's Jira project roles via PERMISSION.

        If ``role_external_id`` is set, only PERMISSION edges to that Role
        document (``externalRoleId``) are counted.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        if role_external_id is None:
            query = f"""
                FOR e IN {CollectionNames.PERMISSION.value}
                    LET to_doc = DOCUMENT(e._to)
                    LET from_doc = DOCUMENT(e._from)
                    FILTER to_doc != null AND from_doc != null
                    FILTER to_doc.connectorId == @cid
                    FILTER IS_SAME_COLLECTION('{CollectionNames.ROLES.value}', to_doc)
                    FILTER IS_SAME_COLLECTION('{CollectionNames.USERS.value}', from_doc)
                    RETURN 1
            """
            bind_vars: Dict[str, Any] = {"cid": connector_id}
        else:
            query = f"""
                FOR e IN {CollectionNames.PERMISSION.value}
                    LET to_doc = DOCUMENT(e._to)
                    LET from_doc = DOCUMENT(e._from)
                    FILTER to_doc != null AND from_doc != null
                    FILTER to_doc.connectorId == @cid
                    FILTER to_doc.externalRoleId == @rid
                    FILTER IS_SAME_COLLECTION('{CollectionNames.ROLES.value}', to_doc)
                    FILTER IS_SAME_COLLECTION('{CollectionNames.USERS.value}', from_doc)
                    RETURN 1
            """
            bind_vars = {"cid": connector_id, "rid": str(role_external_id)}
        result = await self.http_client.execute_aql(query, bind_vars)
        return len(result) if result else 0

    async def count_permission_edges_to_record_groups(
        self, connector_id: str, record_group_external_id: Optional[str] = None,
    ) -> int:
        """Count PERMISSION edges whose head is a RecordGroup (browse / scheme holders).

        If ``record_group_external_id`` is set, only edges targeting that
        RecordGroup (``externalGroupId``) are counted.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        if record_group_external_id is None:
            query = f"""
                FOR e IN {CollectionNames.PERMISSION.value}
                    LET to_doc = DOCUMENT(e._to)
                    FILTER to_doc != null
                    FILTER to_doc.connectorId == @cid
                    FILTER IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', to_doc)
                    RETURN 1
            """
            bind_vars: Dict[str, Any] = {"cid": connector_id}
        else:
            query = f"""
                FOR e IN {CollectionNames.PERMISSION.value}
                    LET to_doc = DOCUMENT(e._to)
                    FILTER to_doc != null
                    FILTER to_doc.connectorId == @cid
                    FILTER to_doc.externalGroupId == @rgid
                    FILTER IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', to_doc)
                    RETURN 1
            """
            bind_vars = {"cid": connector_id, "rgid": str(record_group_external_id)}
        result = await self.http_client.execute_aql(query, bind_vars)
        return len(result) if result else 0

    async def count_app_record_group_edges(self, connector_id: str) -> int:
        """Count BELONGS_TO edges from RecordGroup to App for a connector."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR g IN {CollectionNames.RECORD_GROUPS.value}
                FILTER g.connectorId == @cid
                FOR v, e IN OUTBOUND g {CollectionNames.BELONGS_TO.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.APPS.value}', v)
                    RETURN 1
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id})
        return len(result) if result else 0

    async def count_any_nodes_with_connector_id(self, connector_id: str) -> int:
        """Count any document that still carries this connectorId."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")

        total = 0
        for coll in (
            CollectionNames.RECORDS,
            CollectionNames.RECORD_GROUPS,
            CollectionNames.FILES,
            CollectionNames.LINKS,
            CollectionNames.MAILS,
            CollectionNames.WEBPAGES,
            CollectionNames.COMMENTS,
            CollectionNames.PEOPLE,
            CollectionNames.USERS,
            CollectionNames.GROUPS,
            CollectionNames.ROLES,
            CollectionNames.ORGS,
            CollectionNames.TICKETS,
            CollectionNames.MEETINGS,
            CollectionNames.PROJECTS,
            CollectionNames.DEALS,
            CollectionNames.PRODUCTS,
        ):
            name = coll.value
            query = f"FOR doc IN {name} FILTER doc.connectorId == @cid RETURN 1"
            try:
                result = await self.http_client.execute_aql(query, {"cid": connector_id})
                total += len(result) if result else 0
            except Exception as e:
                # Skip collections that do not exist in this deployment; surface real failures.
                msg = str(e).lower()
                if any(
                    s in msg
                    for s in (
                        "404",
                        "unknown collection",
                        "collection or view not found",
                    )
                ):
                    logger.debug(
                        "Skipping connectorId count for collection %s (not available): %s",
                        name,
                        e,
                    )
                    continue
                logger.warning(
                    "Unexpected error counting connectorId in collection %s: %s",
                    name,
                    e,
                )
                raise

        return total

    # =========================================================================
    # Test Helper Methods - Record Lookups
    # =========================================================================

    async def fetch_record_paths(
        self, connector_id: str, limit: int = 200, *, include_trashed: bool = False,
    ) -> List[Tuple[Optional[str], Optional[str]]]:
        """Return up to *limit* (path, record_name) tuples."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND {_listed("r", include_trashed=include_trashed)}
                LET file_path = (
                    FOR v, e IN OUTBOUND r {CollectionNames.IS_OF_TYPE.value}
                        FILTER IS_SAME_COLLECTION('{CollectionNames.FILES.value}', v)
                        LIMIT 1
                        RETURN v.path
                )[0]
                LIMIT @limit
                RETURN {{
                    path: file_path,
                    record_name: NOT_NULL(r.recordName, r.name)
                }}
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id, "limit": limit})
        return [(rec.get("path"), rec.get("record_name")) for rec in result] if result else []

    async def fetch_record_external_ids(self, connector_id: str, *, include_trashed: bool = False) -> List[str]:
        """The external id of every record of a connector, one entry per record: an id stored twice is there twice."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND {_listed("r", include_trashed=include_trashed)}
                FILTER r.externalRecordId != null
                RETURN r.externalRecordId
        """
        return list(await self.http_client.execute_aql(query, {"cid": connector_id}) or [])

    async def fetch_record_names(self, connector_id: str, *, include_trashed: bool = False) -> List[str]:
        """Return all record_name values for a connector."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND {_listed("r", include_trashed=include_trashed)}
                RETURN NOT_NULL(r.recordName, r.name)
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id})
        return [name for name in result if name] if result else []

    async def get_record_by_name(
        self, connector_id: str, name: str, *, include_trashed: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Retrieve a single Record by record_name. Returns None if not found."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND {_listed("r", include_trashed=include_trashed)}
                FILTER NOT_NULL(r.recordName, r.name) == @name
                LIMIT 1
                RETURN r
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id, "name": name})
        return result[0] if result else None

    async def get_record_parent_group(
        self, connector_id: str, record_name: str
    ) -> Optional[str]:
        """Get the name of the RecordGroup that a Record BELONGS_TO."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid
                FILTER NOT_NULL(r.recordName, r.name) == @name
                FOR g, e IN OUTBOUND r {CollectionNames.BELONGS_TO.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', g)
                    LIMIT 1
                    RETURN g.groupName
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id, "name": record_name})
        return result[0] if result else None

    async def record_path_or_name_contains(
        self, connector_id: str, substring: str, *, include_trashed: bool = False,
    ) -> bool:
        """Return True if at least one Record has path or name containing substring."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND {_listed("r", include_trashed=include_trashed)}
                LET name = NOT_NULL(r.recordName, r.name)
                LET file_path = (
                    FOR v, e IN OUTBOUND r {CollectionNames.IS_OF_TYPE.value}
                        FILTER IS_SAME_COLLECTION('{CollectionNames.FILES.value}', v)
                        LIMIT 1
                        RETURN v.path
                )[0]
                FILTER (file_path != null AND CONTAINS(file_path, @sub)) OR (name != null AND CONTAINS(name, @sub))
                LIMIT 1
                RETURN 1
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id, "sub": substring})
        return len(result) > 0 if result else False

    async def record_name_path_contains(
        self, connector_id: str, record_name: str, path_substring: str, *, include_trashed: bool = False,
    ) -> bool:
        """True if some Record named *record_name* has a File.path containing *path_substring*."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND {_listed("r", include_trashed=include_trashed)}
                FILTER NOT_NULL(r.recordName, r.name) == @name
                FOR v, e IN OUTBOUND r {CollectionNames.IS_OF_TYPE.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.FILES.value}', v)
                    FILTER v.path != null AND CONTAINS(v.path, @sub)
                    LIMIT 1
                    RETURN 1
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "name": record_name, "sub": path_substring}
        )
        return len(result) > 0 if result else False

    # =========================================================================
    # Test Helper Methods - Assertions
    # =========================================================================

    async def assert_min_records(self, connector_id: str, expected_min: int) -> None:
        """Assert that the connector has at least *expected_min* Record documents."""
        actual = await self.count_records(connector_id)
        assert actual >= expected_min, (
            f"Expected at least {expected_min} Record documents for connector {connector_id}, "
            f"found {actual}"
        )

    async def assert_record_groups_and_edges(
        self,
        connector_id: str,
        min_groups: int | None = None,
        min_record_edges: int | None = None,
    ) -> None:
        """Sanity checks on RecordGroup documents and BELONGS_TO edges."""
        groups = await self.count_record_groups(connector_id)
        record_edges = await self.count_record_group_edges(connector_id)

        if min_groups is not None:
            assert groups >= min_groups, (
                f"Expected at least {min_groups} RecordGroup documents, found {groups}"
            )
        if min_record_edges is not None:
            assert record_edges >= min_record_edges, (
                f"Expected at least {min_record_edges} Record->RecordGroup BELONGS_TO edges, "
                f"found {record_edges}"
            )

    async def assert_no_orphan_records(
        self, connector_id: str, max_orphans: int = 1
    ) -> None:
        """Assert every Record has at least one BELONGS_TO edge to a RecordGroup."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid
                LET has_belongs_to = LENGTH(
                    FOR v, e IN OUTBOUND r {CollectionNames.BELONGS_TO.value}
                        FILTER IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', v)
                        LIMIT 1
                        RETURN 1
                ) > 0
                FILTER !has_belongs_to
                RETURN 1
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id})
        orphans = len(result) if result else 0
        if orphans > max_orphans:
            raise AssertionError(
                f"Found {orphans} orphan Record(s) with no BELONGS_TO edge for connector {connector_id} "
                f"(allowed up to {max_orphans})"
            )

    async def assert_app_record_group_edges(
        self, connector_id: str, min_edges: int = 1
    ) -> None:
        """Assert at least *min_edges* RecordGroup → App BELONGS_TO edges."""
        edges = await self.count_app_record_group_edges(connector_id)
        assert edges >= min_edges, (
            f"Expected at least {min_edges} RecordGroup→App BELONGS_TO edges for connector {connector_id}, "
            f"found {edges}"
        )

    async def assert_record_paths_or_names_contain(
        self, connector_id: str, expected_substrings: Iterable[str]
    ) -> None:
        """Assert that for each substring, at least one Record's path or name contains it."""
        for substring in expected_substrings:
            if not await self.record_path_or_name_contains(connector_id, substring):
                n = await self.count_records(connector_id)
                raise AssertionError(
                    f"No Record path or name for connector {connector_id} contained the expected "
                    f"substring '{substring}' (Record count: {n})"
                )

    async def assert_record_not_exists(self, connector_id: str, name: str) -> None:
        """Assert a record with this name does NOT exist."""
        rec = await self.get_record_by_name(connector_id, name)
        assert rec is None, (
            f"Record '{name}' should not exist for connector {connector_id}, but was found"
        )

    # =========================================================================
    # Test Helper Methods - Summaries
    # =========================================================================

    async def graph_summary(self, connector_id: str) -> Dict[str, int]:
        """Return a dict of graph stats for quick debugging.

        Records in the trash count, as their edges do: a deleted connector must leave neither.
        """
        return {
            "records": await self.count_records(connector_id, include_trashed=True),
            "record_groups": await self.count_record_groups(connector_id),
            "user_groups": await self.count_user_groups(connector_id),
            "belongs_to_edges": await self.count_record_group_edges(connector_id),
            "group_hierarchy_edges": await self.count_group_hierarchy_edges(connector_id),
            "parent_child_edges": await self.count_parent_child_edges(connector_id),
            "permission_edges": await self.count_permission_edges(connector_id),
            "permission_user_group_edges": await self.count_user_to_group_permission_edges(connector_id),
            "permission_user_role_edges": await self.count_user_to_role_permission_edges(connector_id),
            "permission_to_record_group_edges": await self.count_permission_edges_to_record_groups(connector_id),
            "app_record_group_edges": await self.count_app_record_group_edges(connector_id),
        }

    async def assert_connector_graph_fully_cleaned(
        self, connector_id: str, timeout: int = 180
    ) -> None:
        """
        Strict cleanup assertion after connector delete.
        Polls until every graph metric for this connector is zero.
        """
        poll_interval = 5
        deadline = time.time() + timeout
        last_summary: Dict[str, int] = {}

        while time.time() < deadline:
            last_summary = await self.graph_summary(connector_id)
            last_summary["any_nodes_with_connector_id"] = await self.count_any_nodes_with_connector_id(
                connector_id
            )
            if all(v == 0 for v in last_summary.values()):
                logger.info(
                    "Graph fully cleaned for connector %s (all counts zero).",
                    connector_id,
                )
                return
            await asyncio.sleep(poll_interval)

        raise AssertionError(
            f"Connector {connector_id} graph not fully cleaned after {timeout}s. "
            f"All counts must be zero after delete. Remaining: {last_summary}. "
            "Fix backend cleanup or increase timeout."
        )

    async def assert_all_records_cleaned(
        self, connector_id: str, timeout: int = 180
    ) -> None:
        """Alias for strict post-delete graph cleanup."""
        await self.assert_connector_graph_fully_cleaned(connector_id, timeout=timeout)

    async def assert_record_count_unchanged(
        self, connector_id: str, expected: int, tolerance: int = 0
    ) -> None:
        """Assert record count equals expected ± tolerance."""
        actual = await self.count_records(connector_id)
        assert abs(actual - expected) <= tolerance, (
            f"Expected ~{expected} records (±{tolerance}), found {actual}"
        )

    async def get_record_parent_path(
        self, connector_id: str, record_name: str, *, include_trashed: bool = False,
    ) -> Optional[str]:
        """Build folder path via BELONGS_TO traversal."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND {_listed("r", include_trashed=include_trashed)}
                FILTER NOT_NULL(r.recordName, r.name) == @name
                FOR g, e IN OUTBOUND r {CollectionNames.BELONGS_TO.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', g)
                    LIMIT 1
                    LET path_parts = (
                        FOR v, e, p IN 0..5 OUTBOUND g {CollectionNames.BELONGS_TO.value}
                            FILTER IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', v)
                            RETURN NOT_NULL(v.groupName, '')
                    )
                    LET filtered_parts = (FOR part IN path_parts FILTER part != '' RETURN part)
                    RETURN LENGTH(filtered_parts) > 0 ? CONCAT_SEPARATOR('/', filtered_parts) : null
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id, "name": record_name})
        return result[0] if result and result[0] else None

    async def assert_record_paths_contain(
        self, connector_id: str, expected_substrings: Iterable[str]
    ) -> None:
        """Assert each substring appears in at least one Record File.path."""
        paths = [p for p, _ in await self.fetch_record_paths(connector_id, limit=500) if p]
        for substring in expected_substrings:
            if not any(substring in p for p in paths):
                raise AssertionError(
                    f"No Record.path for connector {connector_id} contained substring {substring!r}"
                )

    async def record_file_path_for_name(
        self, connector_id: str, record_name: str
    ) -> Optional[str]:
        """Return File.path for the Record with the given display name, if any."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid
                FILTER NOT_NULL(r.recordName, r.name) == @name
                FOR v, e IN OUTBOUND r {CollectionNames.IS_OF_TYPE.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.FILES.value}', v)
                    LIMIT 1
                    RETURN v.path
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id, "name": record_name})
        return str(result[0]) if result and result[0] else None

    async def record_paths_or_names_contain(
        self, connector_id: str, substrings: Iterable[str]
    ) -> bool:
        """True if each substring matches some Record path or name (wait-condition helper)."""
        for substring in substrings:
            if not await self.record_path_or_name_contains(connector_id, substring):
                return False
        return True

    async def assert_record_names_contain(
        self, connector_id: str, expected_names: Iterable[str]
    ) -> None:
        """Assert each expected name exists as a record_name."""
        names = set(await self.fetch_record_names(connector_id))
        for name in expected_names:
            assert name in names, (
                f"Expected record_name not found in graph for connector {connector_id} "
                f"(distinct names: {len(names)})."
            )

    # -------------------------------------------------------------------------
    # User / Organization (e2e user pipeline)
    # -------------------------------------------------------------------------

    async def graph_find_user_by_email(self, email: str) -> dict[str, Any] | None:
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR u IN {CollectionNames.USERS.value}
                FILTER LOWER(u.email) == LOWER(@email)
                LIMIT 1
                RETURN u
        """
        result = await self.http_client.execute_aql(query, {"email": email})
        return result[0] if result else None

    async def graph_find_user_by_user_id(self, user_id: str) -> dict[str, Any] | None:
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR u IN {CollectionNames.USERS.value}
                FILTER u.userId == @userId
                LIMIT 1
                RETURN u
        """
        result = await self.http_client.execute_aql(query, {"userId": user_id})
        return result[0] if result else None

    async def graph_find_org(self, org_id: str) -> dict[str, Any] | None:
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR o IN {CollectionNames.ORGS.value}
                FILTER o.id == @orgId
                LIMIT 1
                RETURN o
        """
        result = await self.http_client.execute_aql(query, {"orgId": org_id})
        return result[0] if result else None

    async def graph_org_exists(self, org_id: str) -> bool:
        return await self.graph_find_org(org_id) is not None

    # =========================================================================
    # Protocol-declared helpers (parity with Neo4j)
    # =========================================================================

    async def record_inherits_permissions(
        self, connector_id: str, external_record_id: str
    ) -> bool:
        """Check if record has an INHERIT_PERMISSIONS edge to its RecordGroup."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND r.externalRecordId == @eid
                LIMIT 1
                LET edges = (
                    FOR v, e IN OUTBOUND r {CollectionNames.INHERIT_PERMISSIONS.value}
                        LIMIT 1
                        RETURN 1
                )
                RETURN LENGTH(edges) > 0
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "eid": external_record_id}
        )
        return bool(result[0]) if result else False

    async def get_sync_point(
        self, connector_id: str, sync_point_key: str, *product_args: Any, **product_kwargs: Any
    ) -> Optional[Dict[str, Any]]:
        """Load a connector sync checkpoint from ``syncPoints``.

        Matches on the suffix of ``syncPointKey`` because the stored key is prefixed with
        ``{orgId}/{connectorId}/{syncDataPointType}/`` (see backend ``SyncPoint``), and tests
        only know the unqualified key.

        The product's own ``get_sync_point(key, collection, transaction, raise_on_error=)`` has the same name:
        a call with more than these two arguments is that one (``upsert_sync_point`` makes it), and goes to it.
        """
        if product_args or product_kwargs:
            return await super().get_sync_point(connector_id, sync_point_key, *product_args, **product_kwargs)
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        # RIGHT(...) rather than ENDS_WITH(...): the latter is not available in the ArangoDB
        # versions this suite runs against.
        query = f"""
            FOR sp IN {CollectionNames.SYNC_POINTS.value}
                FILTER sp.connectorId == @cid
                FILTER RIGHT(sp.syncPointKey, LENGTH(@suffix)) == @suffix
                LIMIT 1
                RETURN sp
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "suffix": sync_point_key}
        )
        return dict(result[0]) if result else None

    async def record_belongs_to_external_group(
        self,
        connector_id: str,
        external_record_id: str,
        external_group_id: str,
    ) -> bool:
        """True if Record has BELONGS_TO → RecordGroup with the given externalGroupId."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND r.externalRecordId == @eid
                LIMIT 1
                FOR g, e IN OUTBOUND r {CollectionNames.BELONGS_TO.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', g)
                    FILTER g.externalGroupId == @gid
                    LIMIT 1
                    RETURN 1
        """
        result = await self.http_client.execute_aql(
            query,
            {
                "cid": connector_id,
                "eid": str(external_record_id),
                "gid": str(external_group_id),
            },
        )
        return bool(result) and len(result) > 0

    async def user_has_direct_record_permission(
        self,
        connector_id: str,
        user_email: str,
        external_record_id: str,
    ) -> bool:
        """True if User -[:PERMISSION]-> Record for this connector external id."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND r.externalRecordId == @eid
                LIMIT 1
                FOR u, e IN INBOUND r {CollectionNames.PERMISSION.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.USERS.value}', u)
                    FILTER LOWER(u.email) == LOWER(@email)
                    LIMIT 1
                    RETURN 1
        """
        result = await self.http_client.execute_aql(
            query,
            {
                "cid": connector_id,
                "eid": str(external_record_id),
                "email": user_email,
            },
        )
        return bool(result) and len(result) > 0

    async def group_has_record_permission(
        self,
        connector_id: str,
        external_group_id: str,
        external_record_id: str,
    ) -> bool:
        """True if the connector's group (by externalGroupId) has PERMISSION on the record."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND r.externalRecordId == @eid
                LIMIT 1
                FOR g, e IN INBOUND r {CollectionNames.PERMISSION.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.GROUPS.value}', g)
                    FILTER g.connectorId == @cid AND LOWER(g.externalGroupId) == LOWER(@gid)
                    LIMIT 1
                    RETURN 1
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "eid": str(external_record_id), "gid": str(external_group_id)}
        )
        return bool(result)

    async def principal_record_permission_label(
        self,
        connector_id: str,
        email: str,
        external_record_id: str,
    ) -> Optional[str]:
        """``"User"`` or ``"Person"`` when that email holds a direct PERMISSION on the record, else None."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND r.externalRecordId == @eid
                LIMIT 1
                FOR p, e IN INBOUND r {CollectionNames.PERMISSION.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.USERS.value}', p)
                        OR IS_SAME_COLLECTION('{CollectionNames.PEOPLE.value}', p)
                    FILTER LOWER(p.email) == LOWER(@email)
                    LIMIT 1
                    RETURN IS_SAME_COLLECTION('{CollectionNames.USERS.value}', p) ? "User" : "Person"
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "eid": str(external_record_id), "email": email}
        )
        return str(result[0]) if result else None

    async def principal_app_relation(
        self,
        connector_id: str,
        email: str,
    ) -> Optional[Dict[str, Any]]:
        """The USER_APP_RELATION from this email's User/Person to the connector's App, or None."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR e IN {CollectionNames.USER_APP_RELATION.value}
                FILTER e._to == CONCAT('{CollectionNames.APPS.value}/', @cid)
                LET p = DOCUMENT(e._from)
                FILTER p != null AND LOWER(p.email) == LOWER(@email)
                LIMIT 1
                RETURN {{
                    label: STARTS_WITH(e._from, '{CollectionNames.USERS.value}/') ? "User" : "Person",
                    isExternalUser: e.isExternalUser == true
                }}
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id, "email": email})
        return dict(result[0]) if result else None

    async def get_app_metadata_by_connector_id(
        self, connector_id: str
    ) -> Optional[AppMetadata]:
        """Load the connector app document (``apps`` collection) as :class:`AppMetadata`."""
        raw = await self.get_document(connector_id, CollectionNames.APPS.value)
        if not raw:
            return None
        doc = dict(raw)
        if "_key" not in doc and doc.get("id") is not None:
            doc["_key"] = str(doc["id"])
        return AppMetadata.from_db_document(doc)

    async def get_app_role_by_external_id(
        self, connector_id: str, role_external_id: str
    ) -> Optional[AppRole]:
        """Load a Jira project role document (by ``externalRoleId``) as :class:`AppRole`."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR role IN {CollectionNames.ROLES.value}
                FILTER role.connectorId == @cid AND role.externalRoleId == @rid
                LIMIT 1
                RETURN role
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "rid": str(role_external_id)}
        )
        if not result:
            return None
        return _app_role_from_arango(dict(result[0]), connector_id)

    async def count_group_members(
        self, connector_id: str, external_group_id: str
    ) -> int:
        """Count users connected to a group via PERMISSION edges (the connector's group-membership edge)."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR g IN {CollectionNames.GROUPS.value}
                FILTER g.connectorId == @cid AND g.externalGroupId == @gid
                LIMIT 1
                FOR v, e IN INBOUND g {CollectionNames.PERMISSION.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.USERS.value}', v)
                    RETURN 1
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "gid": external_group_id}
        )
        return len(result) if result else 0

    async def group_has_member(
        self, connector_id: str, external_group_id: str, user_email: str
    ) -> bool:
        """Whether this user has the connector's group-membership PERMISSION edge to the group."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR g IN {CollectionNames.GROUPS.value}
                FILTER g.connectorId == @cid AND g.externalGroupId == @gid
                LIMIT 1
                FOR v IN INBOUND g {CollectionNames.PERMISSION.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.USERS.value}', v)
                    FILTER LOWER(v.email) == LOWER(@email)
                    LIMIT 1
                    RETURN 1
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "gid": external_group_id, "email": user_email}
        )
        return bool(result)

    async def fetch_records_by_type(
        self, connector_id: str, record_type: str, *, scoped: bool = False, include_trashed: bool = False,
    ) -> List[Dict[str, Any]]:
        """Fetch live records for a connector; ``record_type`` empty string means all types.

        With ``scoped=True`` applies the same live ``BELONGS_TO`` → RecordGroup guard as
        :meth:`count_records_by_type`, so records the source no longer returns drop out after a
        full sync even though their documents survive.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        scope_filter = f"""
                FILTER LENGTH(
                    FOR v IN OUTBOUND r {CollectionNames.BELONGS_TO.value}
                        FILTER IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', v)
                        LIMIT 1
                        RETURN 1
                ) > 0
        """ if scoped else ""
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND {_listed("r", include_trashed=include_trashed)}
                FILTER @rtype == '' OR r.recordType == @rtype
                {scope_filter}
                LIMIT 10000
                RETURN r
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "rtype": record_type}
        )
        return list(result) if result else []

    # =========================================================================
    # Edge-coverage helpers (Jira test plan)
    # =========================================================================

    async def count_records_by_type(
        self, connector_id: str, record_type: str, *, scoped: bool = False, include_trashed: bool = False,
    ) -> int:
        """Count live Record documents filtered by recordType.

        With ``scoped=True`` applies the same live ``BELONGS_TO`` → RecordGroup guard as
        :meth:`count_records`. Default counts every live record of that type for the connector.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        listed = _listed("r", include_trashed=include_trashed)
        if scoped:
            query = f"""
                FOR r IN {CollectionNames.RECORDS.value}
                    FILTER r.connectorId == @cid AND r.recordType == @rtype AND {listed}
                    FILTER LENGTH(
                        FOR v IN OUTBOUND r {CollectionNames.BELONGS_TO.value}
                            FILTER IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', v)
                            LIMIT 1
                            RETURN 1
                    ) > 0
                    RETURN 1
            """
        else:
            query = f"""
                FOR r IN {CollectionNames.RECORDS.value}
                    FILTER r.connectorId == @cid AND r.recordType == @rtype AND {listed}
                    RETURN 1
            """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "rtype": record_type}
        )
        return len(result) if result else 0

    async def count_inherit_permissions_edges(self, connector_id: str) -> int:
        """Aggregate count of INHERIT_PERMISSIONS edges from this connector's records."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid
                FOR v, e IN OUTBOUND r {CollectionNames.INHERIT_PERMISSIONS.value}
                    RETURN 1
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id})
        return len(result) if result else 0

    async def count_record_relation_edges(
        self, connector_id: str, relation_type: str
    ) -> int:
        """Count record-to-record edges with a specific relationshipType."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR e IN {_relation_collection(relation_type)}
                FILTER e.relationshipType == @rtype
                FILTER NOT IS_SAME_COLLECTION('{CollectionNames.RECORD_GROUPS.value}', e._from)
                LET from_doc = DOCUMENT(e._from)
                LET to_doc = DOCUMENT(e._to)
                FILTER from_doc.connectorId == @cid AND to_doc.connectorId == @cid
                RETURN 1
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "rtype": relation_type}
        )
        return len(result) if result else 0

    async def count_entity_relations_edges(
        self, connector_id: str, edge_type: Optional[str] = None
    ) -> int:
        """Count ENTITY_RELATIONS edges (Record -> User: LEAD_BY, ASSIGNED_TO, etc.).

        When ``edge_type`` is None, counts edges of any edgeType originating from this
        connector's records.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        if edge_type is None:
            query = f"""
                FOR e IN {CollectionNames.ENTITY_RELATIONS.value}
                    LET from_doc = DOCUMENT(e._from)
                    FILTER from_doc.connectorId == @cid
                    RETURN 1
            """
            result = await self.http_client.execute_aql(query, {"cid": connector_id})
        else:
            query = f"""
                FOR e IN {CollectionNames.ENTITY_RELATIONS.value}
                    FILTER e.edgeType == @etype
                    LET from_doc = DOCUMENT(e._from)
                    FILTER from_doc.connectorId == @cid
                    RETURN 1
            """
            result = await self.http_client.execute_aql(
                query, {"cid": connector_id, "etype": edge_type}
            )
        return len(result) if result else 0

    async def count_user_app_relation_edges(
        self, connector_id: str, *, external: bool | None = None,
    ) -> int:
        """Count USER_APP_RELATION edges to the App linked to this connector.

        ``external`` narrows to people outside the source directory (``True``) or to
        directory users only (``False``); ``None`` counts both.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR g IN {CollectionNames.RECORD_GROUPS.value}
                FILTER g.connectorId == @cid
                FOR v, e IN OUTBOUND g {CollectionNames.BELONGS_TO.value}
                    FILTER IS_SAME_COLLECTION('{CollectionNames.APPS.value}', v)
                    LIMIT 1
                    FOR u, ue IN INBOUND v {CollectionNames.USER_APP_RELATION.value}
                        FILTER @external == null OR (ue.isExternalUser == true) == @external
                        RETURN 1
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "external": external}
        )
        return len(result) if result else 0

    async def get_record_outgoing_relations(
        self, connector_id: str, external_record_id: str, relation_type: str
    ) -> List[str]:
        """Return externalRecordIds of records reachable via an outbound edge of the given type.

        For parent_child / attachment edges, the connector emits ``parent -> child``
        so this returns the **children**. To resolve the parent, use
        :meth:`get_record_incoming_relations` or the ``parentExternalRecordId`` field.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND r.externalRecordId == @eid
                LIMIT 1
                FOR v, e IN OUTBOUND r {_relation_collection(relation_type)}
                    FILTER e.relationshipType == @rtype
                    RETURN v.externalRecordId
        """
        result = await self.http_client.execute_aql(
            query,
            {"cid": connector_id, "eid": external_record_id, "rtype": relation_type},
        )
        return [str(x) for x in result if x] if result else []

    async def get_record_incoming_relations(
        self, connector_id: str, external_record_id: str, relation_type: str
    ) -> List[str]:
        """Return externalRecordIds of records pointing TO this record via an edge of the given type.

        Inverse of :meth:`get_record_outgoing_relations`. For parent_child / attachment
        edges, this returns the parent (since the connector stores the edge
        ``parent -> child``).
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND r.externalRecordId == @eid
                LIMIT 1
                FOR v, e IN INBOUND r {_relation_collection(relation_type)}
                    FILTER e.relationshipType == @rtype
                    RETURN v.externalRecordId
        """
        result = await self.http_client.execute_aql(
            query,
            {"cid": connector_id, "eid": external_record_id, "rtype": relation_type},
        )
        return [str(x) for x in result if x] if result else []

    async def get_record_outgoing_entity_relations(
        self, connector_id: str, external_record_id: str, edge_type: str
    ) -> List[str]:
        """Return user ids on the receiving end of ENTITY_RELATIONS edges of the given edgeType."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND r.externalRecordId == @eid
                LIMIT 1
                FOR v, e IN OUTBOUND r {CollectionNames.ENTITY_RELATIONS.value}
                    FILTER e.edgeType == @etype
                    RETURN NOT_NULL(v.sourceUserId, NOT_NULL(v.userId, v._key))
        """
        result = await self.http_client.execute_aql(
            query,
            {"cid": connector_id, "eid": external_record_id, "etype": edge_type},
        )
        return [str(x) for x in result if x] if result else []

    async def get_record_parent_external_id(
        self, connector_id: str, external_record_id: str
    ) -> Optional[str]:
        """Return the record's parent external id, or None.

        Stored as ``externalParentId`` (see ``Record.to_arango_base_record``); the alternate
        spelling is kept as a fallback for documents written by older code.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND r.externalRecordId == @eid
                LIMIT 1
                RETURN r.externalParentId != null ? r.externalParentId : r.parentExternalRecordId
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "eid": external_record_id}
        )
        if not result:
            return None
        val = result[0]
        return str(val) if val else None

    async def get_placeholder_records(self, connector_id: str) -> List[Record]:
        """Return every placeholder stub for a connector.

        ``== true`` rather than truthiness: records written before ``isPlaceholder``
        existed have no such field, and ``null != true`` is the intended behaviour.
        """
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND r.isPlaceholder == true
                RETURN r
        """
        result = await self.http_client.execute_aql(query, {"cid": connector_id})
        return [
            Record.from_arango_base_record(self._translate_node_from_arango(doc))
            for doc in (result or [])
            if doc
        ]

    async def get_typed_record_by_external_id(
        self, connector_id: str, external_record_id: str, *, include_trashed: bool = False,
    ) -> Optional[Record]:
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid AND r.externalRecordId == @eid
                FILTER {_listed("r", include_trashed=include_trashed)}
                LIMIT 1
                LET typeDoc = FIRST(
                    FOR v IN OUTBOUND r {CollectionNames.IS_OF_TYPE.value}
                        LIMIT 1
                        RETURN v
                )
                RETURN {{ record: r, typeDoc: typeDoc }}
        """
        result = await self.http_client.execute_aql(
            query, {"cid": connector_id, "eid": external_record_id}
        )
        if not result or not result[0]:
            return None
        row = result[0]
        record_dict = row.get("record") or {}
        type_doc = row.get("typeDoc")
        try:
            return self._create_typed_record_from_arango(record_dict, type_doc)
        except ValueError:
            rd = self._translate_node_from_arango(record_dict)
            return Record.from_arango_base_record(rd)

    async def find_edges_between(
        self,
        from_collection: str,
        from_key: str,
        to_collection: str,
        to_key: str,
        edge_collection: str,
    ) -> List[Dict[str, Any]]:
        """Return raw edge documents between two specific vertices in a given edge collection."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        query = """
            FOR e IN @@edge_coll
                FILTER e._from == @from_id AND e._to == @to_id
                RETURN e
        """
        from_id = f"{from_collection}/{from_key}"
        to_id = f"{to_collection}/{to_key}"
        result = await self.http_client.execute_aql(
            query,
            {
                "@edge_coll": edge_collection,
                "from_id": from_id,
                "to_id": to_id,
            },
        )
        return list(result) if result else []

    # =========================================================================
    # Delete footprints. A handle is the document _id ("<collection>/<key>").
    # Edges are found by their _from/_to, so an edge left pointing at a deleted
    # node is still counted; walking out from surviving nodes would miss it.
    # =========================================================================

    async def connector_node_handles(self, connector_id: str) -> List[str]:
        """Every node a connector (or knowledge base) owns: documents carrying its
        connectorId, the document keyed by the connector id, and its records' type docs."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        handles: set = set()
        for collection, _schema in NODE_COLLECTIONS:
            if not await self.http_client.has_collection(collection):
                continue
            rows = await self.http_client.execute_aql(
                "FOR d IN @@c FILTER d.connectorId == @cid OR d._key == @cid RETURN d._id",
                {"@c": collection, "cid": connector_id},
            )
            handles.update(rows or [])
        rows = await self.http_client.execute_aql(
            f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r.connectorId == @cid
                FOR t IN 1..1 OUTBOUND r {CollectionNames.IS_OF_TYPE.value}
                    RETURN DISTINCT t._id
            """,
            {"cid": connector_id},
        )
        handles.update(rows or [])
        return sorted(handles)

    async def record_node_handles(self, record_ids: Iterable[str]) -> List[str]:
        """The given records and their type documents (files, mails, ...)."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        rows = await self.http_client.execute_aql(
            f"""
            FOR r IN {CollectionNames.RECORDS.value}
                FILTER r._key IN @ids
                LET types = (FOR t IN 1..1 OUTBOUND r {CollectionNames.IS_OF_TYPE.value} RETURN t._id)
                FOR h IN APPEND([r._id], types)
                    RETURN DISTINCT h
            """,
            {"ids": list(record_ids)},
        )
        return sorted(rows or [])

    async def count_existing_nodes(self, handles: Iterable[str]) -> int:
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        rows = await self.http_client.execute_aql(
            "FOR h IN @handles FILTER DOCUMENT(h) != null COLLECT WITH COUNT INTO c RETURN c",
            {"handles": list(handles)},
        )
        return int(rows[0]) if rows else 0

    async def count_edges_touching(self, handles: Iterable[str], *, excluding: Iterable[str] = ()) -> int:
        """Edges in any edge collection but *excluding* with either end on one of these nodes."""
        if not self.http_client:
            raise RuntimeError("Provider not connected")
        wanted = list(handles)
        skipped = set(excluding)
        seen: set = set()
        for collection, _schema in EDGE_COLLECTIONS:
            if collection in skipped or not await self.http_client.has_collection(collection):
                continue
            rows = await self.http_client.execute_aql(
                "FOR e IN @@c FILTER e._from IN @h OR e._to IN @h RETURN e._id",
                {"@c": collection, "h": wanted},
            )
            seen.update(rows or [])
        return len(seen)
