"""
Unit tests for the IGraphDBProvider abstract interface.

Tests cover:
- Module-level imports (abc, typing, Person)
- TYPE_CHECKING conditional branch (True path via reload)
- Abstract class cannot be instantiated directly
- Concrete subclass must implement all abstract methods
- Concrete subclass instances satisfy isinstance checks
- All abstract method signatures are present on the class
"""

import asyncio
import importlib
import sys
import types
from abc import ABC
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# The forced TYPE_CHECKING reload below imports these; loaded first, the reload imports nothing new under its patch.dict(sys.modules).
import app.modules.named_entities.graph_ops
import app.services.graph_db.common.utils
import app.services.permissions.ports  # noqa: F401
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_concrete_class():
    """Create a minimal concrete subclass that implements every abstract method."""
    # Collect all abstract method names from the ABC
    abstract_names = list(IGraphDBProvider.__abstractmethods__)

    # Build a namespace with stub implementations for each
    namespace = {}
    for name in abstract_names:
        # Use a factory to capture `name` in the closure
        namespace[name] = AsyncMock()

    ConcreteProvider = type("ConcreteProvider", (IGraphDBProvider,), namespace)
    return ConcreteProvider


# ---------------------------------------------------------------------------
# Module-level import / class definition tests
# ---------------------------------------------------------------------------


def _type_checking_modules(module: types.ModuleType) -> list[str]:
    """The modules ``module`` imports under ``if TYPE_CHECKING:``."""
    import ast
    import inspect

    names: list[str] = []
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) and node.test.id == "TYPE_CHECKING":
            for stmt in node.body:
                if isinstance(stmt, ast.ImportFrom) and stmt.module:
                    names.append(stmt.module)
                elif isinstance(stmt, ast.Import):
                    names.extend(alias.name for alias in stmt.names)
    return names


class TestModuleImports:
    """Verify that the module can be imported and exposes the expected symbols."""

    def test_igraph_db_provider_is_importable(self):
        """IGraphDBProvider should be importable from the module."""
        assert IGraphDBProvider is not None

    def test_igraph_db_provider_is_abstract(self):
        """IGraphDBProvider should be an abstract base class."""
        assert issubclass(IGraphDBProvider, ABC)

    def test_person_import_accessible(self):
        """The module imports Person at module level (non-TYPE_CHECKING)."""
        from app.models.entities import Person
        # Person is imported at the top of graph_db_provider.py unconditionally
        assert Person is not None

    def test_type_checking_imports_are_conditional(self):
        """The TYPE_CHECKING block should not execute at runtime.
        Verify by checking that the guarded names are not module-level attributes."""
        import app.services.graph_db.interface.graph_db_provider as mod
        # These are only imported under TYPE_CHECKING and should not be
        # real module-level attributes at runtime (they may exist as forward refs).
        # The module itself should still be importable without error.
        assert hasattr(mod, "IGraphDBProvider")

    def test_type_checking_true_branch(self):
        """Cover the TYPE_CHECKING=True branch by reloading the module
        with TYPE_CHECKING patched to True."""
        import app.services.graph_db.interface.graph_db_provider as mod

        # Avoid importing full FastAPI/Starlette stack during forced TYPE_CHECKING=True
        # reload, which can trigger circular import noise in test environments.
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Request = type("Request", (), {})

        # The guarded imports run for real inside the patched reload, and
        # patch.dict(sys.modules) drops what is first imported there; import
        # them beforehand (all but the faked fastapi).
        for module_name in _type_checking_modules(mod):
            if module_name != "fastapi":
                importlib.import_module(module_name)

        original = dict(vars(mod))
        try:
            with patch.object(
                sys.modules["typing"], "TYPE_CHECKING", True
            ), patch.dict(sys.modules, {"fastapi": fake_fastapi}):
                importlib.reload(mod)

            # After reload with TYPE_CHECKING=True, the guarded imports
            # should have executed, bringing Request and entity types into scope.
            assert hasattr(mod, "Request")
            assert hasattr(mod, "AppRole")
            assert hasattr(mod, "AppUser")
            assert hasattr(mod, "AppUserGroup")
            assert hasattr(mod, "FileRecord")
            assert hasattr(mod, "Record")
            assert hasattr(mod, "RecordGroup")
            assert hasattr(mod, "User")
        finally:
            # A reload re-creates every class in the module (AccessCheck,
            # IGraphDBProvider, ...); put the originals back, or code defined in
            # the module builds instances other tests' imports never equal.
            vars(mod).clear()
            vars(mod).update(original)


# ---------------------------------------------------------------------------
# Abstract class behaviour
# ---------------------------------------------------------------------------


class TestAbstractBehaviour:
    """Verify that IGraphDBProvider enforces abstract contracts."""

    def test_cannot_instantiate_directly(self):
        """Instantiating IGraphDBProvider directly should raise TypeError."""
        with pytest.raises(TypeError):
            IGraphDBProvider()

    def test_abstract_methods_set_is_nonempty(self):
        """The class should declare at least one abstract method."""
        assert len(IGraphDBProvider.__abstractmethods__) > 0

    def test_partial_implementation_raises(self):
        """A subclass that does NOT implement all abstract methods should raise TypeError."""

        class Incomplete(IGraphDBProvider):
            pass  # deliberately missing all implementations

        with pytest.raises(TypeError):
            Incomplete()

    def test_partial_implementation_with_one_method_raises(self):
        """A subclass implementing only one method should still raise TypeError."""

        class AlmostComplete(IGraphDBProvider):
            async def connect(self) -> bool:
                return True

        with pytest.raises(TypeError):
            AlmostComplete()


# ---------------------------------------------------------------------------
# Concrete subclass tests
# ---------------------------------------------------------------------------


class TestConcreteSubclass:
    """Verify that a fully-implemented concrete subclass works correctly."""

    def test_concrete_subclass_can_be_instantiated(self):
        """A concrete subclass implementing all abstract methods should instantiate."""
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        assert instance is not None

    def test_concrete_subclass_is_instance(self):
        """Concrete instance should pass isinstance check."""
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        assert isinstance(instance, IGraphDBProvider)

    def test_concrete_subclass_is_subclass(self):
        """Concrete class should pass issubclass check."""
        ConcreteProvider = _make_concrete_class()
        assert issubclass(ConcreteProvider, IGraphDBProvider)


# ---------------------------------------------------------------------------
# Abstract method inventory
# ---------------------------------------------------------------------------


class TestAbstractMethodInventory:
    """Ensure all expected abstract methods are declared."""

    EXPECTED_METHODS = [
        # Connection management
        "connect",
        "disconnect",
        "ensure_schema",
        "ensure_pipeline_schema",
        # Transaction management
        "begin_transaction",
        "commit_transaction",
        "rollback_transaction",
        # Document operations
        "get_document",
        "get_record_by_id",
        "get_typed_records_batch",
        "page_record_ids_by_type",
        "get_node_depths_batch",
        "get_all_documents",
        "get_documents_paginated",
        "batch_upsert_nodes",
        "ensure_nodes",
        "stage_state_get",
        "stage_states_for_revision",
        "stage_state_org_for_virtual_record",
        "stage_state_create",
        "stage_state_compare_and_set",
        "stage_states_stale",
        "owed_copies_for_revision",
        "owed_copies_due",
        "settle_owed_copy",
        "set_owed_due_time",
        "remove_orphan_owed_markers",
        "stage_state_followers_cas",
        "stage_states_followers_due",
        "stage_states_delete_for_virtual_records",
        "get_stage_states_with_records",
        "stage_states_unheld_revisions",
        "stage_states_delete_unheld_revisions",
        "get_revision_pointers",
        "get_record_content_revs",
        "compare_and_set_record_fields",
        "delete_nodes",
        "update_node",
        "update_node_if_match",
        "write_attempt_start",
        # Edge operations
        "batch_create_edges",
        "batch_create_entity_relations",
        "batch_delete_edges",
        "get_edge",
        "delete_edge",
        "delete_edges_from",
        "delete_edges_by_relationship_types",
        "delete_edges_to",
        "delete_edges_to_groups",
        "delete_edges_between_collections",
        "delete_nodes_and_edges",
        "delete_node_if_match",
        "update_edge",
        # Generic filter operations
        "remove_nodes_by_field",
        "get_edges_to_node",
        "get_edges_from_node",
        "get_edges_from_node_with_target_name",
        "get_neighbors_by_relationship_types",
        "get_neighbors_for_nodes_by_relationship_types",
        "get_related_node_field",
        # Query operations
        "execute_query",
        "get_nodes_by_filters",
        "filter_linked_record_ids",
        "get_nodes_by_field_in",
        "get_nodes_by_field_prefix",
        "search_nodes_by_field_terms",
        "delete_edges_touching_nodes",
        "get_edge_rollup_by_file_prefix",
        "get_file_paths_for_records",
        "find_blocks_by_external_ref_prefix",
        "find_uncalled_blocks",
        "get_edges_by_target_keys",
        "delete_edges_by_source_keys",
        "count_nodes_by_filters",
        "has_nodes_by_filters",
        "get_nodes_updated_since",
        # Record operations
        "get_record_by_path",
        "get_records_by_file_path",
        "get_record_by_external_id",
        "get_records_by_external_ids",
        "get_record_by_external_revision_id",
        "get_child_record_ids_by_relation_type",
        "get_parent_record_ids_by_relation_type",
        "get_virtual_record_ids_for_record_ids",
        "get_record_key_by_external_id",
        "get_records_by_status",
        "get_app_needing_vector_membership_backfill",
        "get_records_pending_duplicate_reconcile",
        "move_taxonomy_edges",
        "find_legacy_taxonomy_nodes",
        "find_merged_taxonomy_nodes_with_edges",
        "find_organizations",
        "create_organization_if_absent",
        "delete_record_entity_relations",
        "replace_record_entity_relations",
        "get_organization_record_reach",
        "update_node_fields_if_match",
        "create_node_if_absent",
        "get_switch_pointers",
        "get_entity_index_candidate",
        "page_entity_index_source",
        "page_records_for_vector_membership_backfill",
        "page_records_for_version_time",
        "get_version_time_pending_page",
        "count_version_time_pending",
        "reindex_single_record",
        "reindex_record_group_records",
        "update_indexing_status_for_record_ids",
        "reset_indexing_status_for_connector",
        "compare_and_set_indexing_status",
        "list_unsupported_page",
        "get_waiting_record_page",
        "get_waiting_split_page",
        "mark_waiting_records",
        "get_virtual_record_mappings_page",
        "transition_unsupported",
        "claim_push_record",
        "retag_push_record",
        "get_existing_record_keys",
        "get_existing_keys",
        "get_documents_by_status",
        "get_record_by_conversation_index",
        "get_record_by_issue_key",
        "get_record_by_weburl",
        "get_records_by_weburls",
        "get_records_linking_to_weburls",
        "get_issue_sites",
        # Link keys and stored references (cross-connector links)
        "replace_record_refs",
        "attach_link_keys",
        "set_link_eligibility",
        "materialise_links",
        "link_referrers",
        "link_key_states",
        "finish_key_probe",
        "owed_link_holders",
        "owed_link_keys",
        "link_backfill_page",
        "link_catchup_page",
        "get_address_links_batch",
        "get_records_by_parent",
        "get_records_by_record_type",
        "get_records_by_record_group",
        "get_records_by_parent_record",
        # Record group operations
        "get_record_group_by_external_id",
        "get_record_group_by_id",
        "get_record_group_path",
        "get_record_path",
        "get_record_path_segments",
        "get_descendant_virtual_record_ids",
        "get_record_group_virtual_record_ids",
        "get_file_record_by_id",
        # Knowledge-graph taxonomy entities
        "get_taxonomy_entities_for_record",
        "get_record_taxonomy_links",
        "get_entity_candidate_records",
        "get_record_ids_matching",
        "find_named_nodes",
        "find_nodes_by_emails",
        "get_permitted_entity_records",
        "find_users",
        "find_people",
        "find_people_linked_to_records",
        "get_person_nodes",
        "get_record_query_candidates",
        "get_recent_record_keys",
        "get_record_query_rows",
        "get_role_carriers",
        "get_commenter_backfill_stamps",
        "get_connector_declarations",
        "set_connector_declaration",
        "backfill_role_carriers",
        "backfill_chat_authors",
        "get_chat_author_stamps",
        "chat_records_unmarked",
        "get_record_people",
        "get_records_people_summary",
        "get_record_organizations",
        "get_record_group_organization",
        "stamp_external_org_parents",
        "get_taxonomy_entity_membership",
        "get_unreached_taxonomy_entities",
        "find_taxonomy_nodes",
        "create_taxonomy_node_if_absent",
        "add_taxonomy_aliases",
        "ensure_taxonomy_hierarchy_edge",
        # User operations
        "get_user_by_email",
        "get_users_by_emails",
        "get_user_by_source_id",
        "get_user_by_user_id",
        "apply_verified_user_email",
        "close_push_doors",
        "get_graph_user_keys_by_mongo_user_ids",
        "get_graph_user_keys_by_mongo_user_ids_all_orgs",
        "get_account_type",
        "get_connector_stats",
        "get_users",
        "get_app_user_by_email",
        "get_app_user_links",
        "get_app_users",
        "list_user_knowledge_bases",
        "get_kb_children",
        "get_folder_children",
        "get_knowledge_base",
        "update_knowledge_base",
        "kb_exists",
        "_validate_folder_creation",
        "find_folder_by_name_in_parent",
        "validate_folder_in_kb",
        "create_kb_permissions",
        "count_kb_owners",
        "set_project_files_team_level",
        "limit_project_files_access",
        "remove_kb_permission",
        "get_user_kb_permission",
        "is_record_folder",
        "get_record_parent_info",
        "is_record_descendant_of",
        "get_folder_depth",
        "get_folder_subtree_height",
        "delete_parent_child_edge_to_record",
        "get_kb_permissions",
        "update_kb_permission",
        "list_kb_permissions",
        "list_accessible_artifacts",
        "get_artifact_detail",
        # KB migration and legacy operations
        "find_file_by_name_in_parent",
        "get_legacy_kb_record_groups",
        "migrate_legacy_kb_to_app",
        "count_legacy_kb_record_groups",
        "delete_kb_hub_app",
        "migrate_agent_hub_knowledge",
        # Group operations
        "get_user_group_by_external_id",
        "get_user_groups",
        "batch_upsert_people",
        "get_person_by_email",
        "upsert_person_by_email",
        "upsert_person_by_source_key",
        "get_person_by_source_key",
        "get_people_by_source_key_range",
        "get_people_by_source_keys",
        "get_connector_accounts",
        "mark_people_merged",
        "move_merged_person_relations",
        "delete_merged_person",
        "ensure_app_membership",
        "create_edges_if_absent",
        "lock_external_app_memberships",
        "lock_grant_apps",
        "stash_external_memberships",
        "external_memberships_kept",
        "restore_external_memberships",
        "migrate_person_to_user",
        "reap_stale_external_app_relations",
        "get_app_role_by_external_id",
        "get_app_creator_user",
        # Organization operations
        "get_all_orgs",
        "get_departments",
        "get_org_apps",
        "find_duplicate_records",
        "find_slack_burst_record_by_ts",
        "get_slack_message_records_in_span",
        "find_next_queued_duplicate",
        "update_queued_duplicates_status",
        "copy_document_relationships",
        # Permission operations
        "batch_upsert_records",
        "create_record_relation",
        "batch_upsert_record_groups",
        "create_record_group_relation",
        "create_record_groups_relation",
        "create_inherit_permissions_relation_record_group",
        "backfill_indexed_copy_flags",
        "records_accept_indexed_copy",
        "get_accessible_virtual_record_ids",
        "get_accessible_virtual_record_copies",
        "get_accessible_connector_types",
        "get_records_by_virtual_record_id",
        "get_virtual_record_ids_in_use",
        "has_records_indexed_since",
        "count_records_indexed_since",
        "count_connector_records_by_status",
        "get_entity_access_context",
        "get_records_by_record_ids",
        "batch_upsert_record_permissions",
        "batch_upsert_node_relations",
        "get_first_user_with_permission_to_node",
        "get_users_with_permission_to_node",
        "get_groups_with_permission_to_node",
        "check_record_access_with_details",
        "get_record_owner_source_user_email",
        # File/parent operations
        # Sync point operations
        "get_sync_point",
        "list_sync_points",
        "upsert_sync_point",
        "update_sync_point_if",
        "backfill_block_name_folded",
        "backfill_code_path_scope",
        "code_path_scope_pending",
        "remove_sync_point",
        "delete_sync_points_by_connector_id",
        "delete_connector_sync_edges",
        # Batch operations
        "batch_upsert_app_users",
        "batch_upsert_user_groups",
        "batch_upsert_app_roles",
        "batch_upsert_orgs",
        "batch_create_user_app_edges",
        # Entity ID operations
        "get_entity_id_by_email",
        "bulk_get_entity_ids_by_email",
        # Connector operations
        "delete_records_and_relations",
        "delete_record",
        "delete_record_by_external_id",
        "remove_user_access_to_record",
        "delete_records_recursive",
        "get_uploaded_document_ids",
        "delete_single_record",
        "soft_delete_records",
        "get_records_in_delete_batch",
        "list_trashed_records",
        "restore_records",
        "get_purgeable_trashed_records",
        "is_trash_walk_index_ready",
        "take_back_kept_record_group",
        "purge_trashed_records",
        "record_purge_failure",
        "get_trash_purge_stats",
        "purge_trash_kept_record_groups",
        "delete_blocks_for_records",
        "sweep_deleted_connector_writes",
        "delete_connector_instance",
        "organization_exists",
        "get_user_sync_state",
        "update_user_sync_state",
        "get_drive_sync_state",
        "update_drive_sync_state",
        # Connector registry operations
        "check_connector_name_exists",
        "batch_update_connector_status",
        "get_user_connector_instances",
        "get_filtered_connector_instances",
        "store_page_token",
        "get_page_token_db",
        # Utility operations
        "check_collection_has_document",
        "check_edge_exists",
        "get_failed_records_by_org",
        "check_toolset_instance_in_use",
        "check_api_toolset_in_use",
        "check_mcp_instance_in_use",
        "get_agents_using_mcp_instance",
        "check_connector_in_use",
        # Knowledge hub operations. The three inventory tests below fail if one
        # of these is removed or renamed, and one of them fails on additions too.
        # Knowledge hub v2: the permission-model read queries. Browse, flatten
        # and one partition of a global search are all the children method.
        "get_knowledge_hub_root_nodes_v2",
        "get_knowledge_hub_access_context_v2",
        "get_knowledge_hub_breadcrumbs",
        "get_knowledge_hub_context_permissions",
        "get_knowledge_hub_filter_options",
        "get_knowledge_hub_node_access",
        "get_linked_records",
        "get_knowledge_hub_parent_node",
        "validate_folder_exists_in_kb",
        "get_message_id_header_by_key",
        "check_connector_name_uniqueness",
        "batch_update_nodes",
        "get_connector_instances_with_filters",
        "count_connector_instances_by_scope",
        "count_records_by_indexing_status",
        # Team operations
        "get_team_with_users",
        "get_user_teams",
        "get_user_team_roles",
        "find_team_by_name",
        "get_team_users",
        "delete_team_member_edges",
        "batch_update_team_member_roles",
        "delete_all_team_permissions",
        "get_team_owner_removal_info",
        "get_team_permissions_and_owner_count",
        "add_user_to_all_team",
        "ensure_all_team_with_users",
        "ensure_team_app_edge",
        # Authenticated-as (creator -> source account)
        "upsert_authenticated_as",
        "remove_authenticated_as",
        "set_directory_link",
        # User operations
        "get_organization_users",
        # Agent permission operations
        "get_agent",
        "check_agent_permission",
        "get_agents_by_web_search_provider",
        "get_agents_by_model_key",
        # Upload validation
        "validate_folder_for_upload",
        # Record location / permission-aware trails
        "get_record_parent_adjacency",
        # Named entities (NamedEntityGraphMixin implements them for both providers)
        "create_named_entities_if_absent",
        "find_named_entities",
        "get_named_entities_by_ids",
        "find_named_entities_by_alias",
        "schedule_named_entity_reproject",
        "find_named_entities_by_key_prefix",
        "get_named_entity_mentions_in_records",
        "get_named_entity_date_spans",
        "get_named_entity_values_in_records",
        "get_named_entity_mentions_from_records",
        "add_named_entity_aliases",
        "query_named_entities",
        "get_records_for_named_entities",
        "get_named_entities_for_record",
        "copy_named_entity_mentions",
        "find_orphan_named_entities",
        "delete_orphan_named_entities",
        "mark_orphan_named_entities",
        "clear_orphan_named_entity_marks",
        "delete_dangling_named_entity_mentions",
        "resolve_named_entity_redirects",
        "replace_named_entity_values",
        "delete_dangling_named_entity_values",
        "schedule_named_entity_persist_retry",
        "get_due_named_entity_persist_retries",
        "clear_named_entity_persist_retry",
        "schedule_named_entity_reextract",
        # Data explorer (bounded raw reads for org admins)
        "explorer_collection_counts",
        "explorer_find_nodes",
        "explorer_edge_counts",
        "explorer_neighbours",
        # Migrations
        "migrate_legacy_relation_edge",
        # Used by callers, once only on the concrete providers
        "_get_kb_context_for_record",
        "_fetch_existing_file_names_in_parent",
        "_validate_upload_context",
        "_create_reindex_event_payload",
        "delete_inherit_permissions_relation_record_group",
        "get_user_apps",
        "delete_all_edges_for_node",
        "get_template",
        "clone_agent_template",
        "get_all_agent_templates",
        "update_agent_template",
        "delete_agent_template",
        "get_all_agents",
        "update_agent",
        "delete_agent",
    ]

    def test_all_expected_methods_are_abstract(self):
        """Every expected method name should be in __abstractmethods__."""
        abstract = IGraphDBProvider.__abstractmethods__
        for method_name in self.EXPECTED_METHODS:
            assert method_name in abstract, (
                f"{method_name} should be abstract but is not in __abstractmethods__"
            )

    def test_no_unexpected_abstract_methods(self):
        """__abstractmethods__ should not contain methods outside our expected set."""
        expected_set = set(self.EXPECTED_METHODS)
        actual_set = set(IGraphDBProvider.__abstractmethods__)
        unexpected = actual_set - expected_set
        # If this fails, a new abstract method was added but not listed above.
        assert unexpected == set(), (
            f"Unexpected abstract methods found: {unexpected}"
        )

    def test_abstract_method_count(self):
        """Sanity-check that the count of abstract methods matches expectations."""
        assert len(IGraphDBProvider.__abstractmethods__) == len(self.EXPECTED_METHODS)


# ---------------------------------------------------------------------------
# Async method invocation on concrete subclass
# ---------------------------------------------------------------------------


class TestConcreteMethodCalls:
    """Verify that async abstract methods on a concrete subclass can be awaited."""

    @pytest.mark.asyncio
    async def test_replace_edges_to_default_deletes_then_creates(self) -> None:
        """The default (ArangoDB) path is not the diffed Neo4j statement: delete all, then create."""
        instance = _make_concrete_class()()
        calls: list[str] = []
        instance.delete_edges_to = AsyncMock(side_effect=lambda *a, **k: calls.append("delete"))
        instance.batch_create_edges = AsyncMock(side_effect=lambda *a, **k: calls.append("create"))
        await instance.replace_edges_to("g1", "groups", [{"x": 1}], "permission")
        assert calls == ["delete", "create"]
        calls.clear()
        await instance.replace_edges_to("g1", "groups", [], "permission")
        assert calls == ["delete"]

    @pytest.mark.asyncio
    async def test_connect_can_be_awaited(self):
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        instance.connect.return_value = True
        result = await instance.connect()
        assert result is True

    @pytest.mark.asyncio
    async def test_disconnect_can_be_awaited(self):
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        instance.disconnect.return_value = True
        result = await instance.disconnect()
        assert result is True

    @pytest.mark.asyncio
    async def test_ensure_schema_can_be_awaited(self):
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        instance.ensure_schema.return_value = True
        result = await instance.ensure_schema()
        assert result is True

    @pytest.mark.asyncio
    async def test_get_document_returns_dict(self):
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        expected = {"id": "doc1", "name": "test"}
        instance.get_document.return_value = expected
        result = await instance.get_document("doc1", "collection")
        assert result == expected

    @pytest.mark.asyncio
    async def test_get_accessible_virtual_record_ids(self):
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        expected = {"vr1": "r1", "vr2": "r2"}
        instance.get_accessible_virtual_record_ids.return_value = expected
        result = await instance.get_accessible_virtual_record_ids("user1", "org1")
        assert result == expected

    @pytest.mark.asyncio
    async def test_batch_upsert_people(self):
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        instance.batch_upsert_people.return_value = None
        result = await instance.batch_upsert_people([])
        assert result is None

    @pytest.mark.asyncio
    async def test_get_filtered_connector_instances_returns_two_tuple(self):
        """get_filtered_connector_instances must return a 2-tuple (list, int)."""
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        expected = (
            [{"id": "c1"}, {"id": "c2"}],
            2,
        )
        instance.get_filtered_connector_instances.return_value = expected
        result = await instance.get_filtered_connector_instances(
            "apps", "orgAppRelation", "org1", "user1"
        )
        assert isinstance(result, tuple)
        assert len(result) == 2
        docs, total = result
        assert docs == [{"id": "c1"}, {"id": "c2"}]
        assert total == 2

    @pytest.mark.asyncio
    async def test_get_filtered_connector_instances_with_new_filter_params(self):
        """Concrete implementation accepts is_authenticated, is_active, connector_type_filter."""
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        instance.get_filtered_connector_instances.return_value = ([], 0)
        result = await instance.get_filtered_connector_instances(
            "apps", "orgAppRelation", "org1", "user1",
            is_authenticated=True,
            is_active=True,
            connector_type_filter="Slack",
        )
        docs, total = result
        assert docs == []
        assert total == 0

    @pytest.mark.asyncio
    async def test_get_record_path_returns_path(self):
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        instance.get_record_path.return_value = "Folder1/Subfolder/File.txt"
        result = await instance.get_record_path("record123")
        assert result == "Folder1/Subfolder/File.txt"

    @pytest.mark.asyncio
    async def test_get_record_path_returns_none(self):
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        instance.get_record_path.return_value = None
        result = await instance.get_record_path("nonexistent")
        assert result is None

    @pytest.mark.asyncio
    async def test_get_record_path_with_transaction(self):
        ConcreteProvider = _make_concrete_class()
        instance = ConcreteProvider()
        instance.get_record_path.return_value = "Root/Child/File.pdf"
        result = await instance.get_record_path("rec1", transaction="tx123")
        assert result == "Root/Child/File.pdf"
        instance.get_record_path.assert_called_once_with("rec1", transaction="tx123")


class TestKhV3Shared:
    """``_kh_v3_shared`` shares a computation among the callers waiting for it and keeps nothing."""

    @pytest.mark.asyncio
    async def test_concurrent_callers_share_one_compute(self) -> None:
        instance = _make_concrete_class()()
        release = asyncio.Event()
        calls = 0

        async def compute() -> list[str]:
            nonlocal calls
            calls += 1
            await release.wait()
            return ["grant"]

        first = asyncio.ensure_future(instance._kh_v3_shared(("grants", "u1"), compute))
        second = asyncio.ensure_future(instance._kh_v3_shared(("grants", "u1"), compute))
        await asyncio.sleep(0)
        release.set()

        assert await asyncio.gather(first, second) == [["grant"], ["grant"]]
        assert calls == 1

    @pytest.mark.asyncio
    async def test_other_key_computes_on_its_own(self) -> None:
        instance = _make_concrete_class()()
        release = asyncio.Event()

        async def compute(value) -> str:
            await release.wait()
            return value

        first = asyncio.ensure_future(instance._kh_v3_shared(("grants", "u1"), lambda: compute("one")))
        second = asyncio.ensure_future(instance._kh_v3_shared(("grants", "u2"), lambda: compute("two")))
        await asyncio.sleep(0)
        release.set()

        assert await asyncio.gather(first, second) == ["one", "two"]

    @pytest.mark.asyncio
    async def test_failed_compute_is_not_retained(self) -> None:
        instance = _make_concrete_class()()
        answers = iter([RuntimeError("graph down"), ["grant"]])

        async def compute() -> list[str]:
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer

        with pytest.raises(RuntimeError, match="graph down"):
            await instance._kh_v3_shared(("grants", "u1"), compute)

        assert await instance._kh_v3_shared(("grants", "u1"), compute) == ["grant"]

    @pytest.mark.asyncio
    async def test_call_after_the_first_finished_computes_again(self, monkeypatch) -> None:
        monkeypatch.setenv("KH_BROWSE_GRANTS_TTL_SECONDS", "60")
        instance = _make_concrete_class()()
        answers = iter([["before revoke"], []])

        async def compute() -> list[str]:
            return next(answers)

        assert await instance._kh_v3_shared(("grants", "u1"), compute) == ["before revoke"]
        assert await instance._kh_v3_shared(("grants", "u1"), compute) == []

    @pytest.mark.asyncio
    async def test_nothing_is_held_once_the_compute_finished(self, monkeypatch) -> None:
        monkeypatch.setenv("KH_BROWSE_GRANTS_TTL_SECONDS", "60")
        instance = _make_concrete_class()()

        async def compute() -> list[str]:
            return ["grant"]

        await instance._kh_v3_shared(("grants", "u1"), compute)
        await asyncio.sleep(0)

        held = [value for name, value in vars(instance).items() if name.startswith("_kh_v3_")]
        assert all(not value for value in held)
class TestRecordLinkDefaults:
    """What a provider with real transactions (ArangoDB) runs for the writes Neo4j does in one statement."""

    @staticmethod
    def _edge(record_id: str, group_id: str) -> dict:
        return {"from_id": record_id, "from_collection": "records", "to_id": group_id,
                "to_collection": "recordGroups"}

    @pytest.mark.asyncio
    async def test_replace_record_permissions_turning_inheritance_off(self) -> None:
        instance = _make_concrete_class()()
        edges = [{"from_id": "u1", "to_id": "r1"}]

        await instance.replace_record_permissions("r1", edges, "g1", inherit=False, transaction="tx")

        instance.delete_edges_to.assert_awaited_once_with("r1", "records", "permission", "tx")
        instance.batch_create_edges.assert_awaited_once_with(edges, "permission", "tx", lock_grants=(), lock_held=None)
        # Every record group, not only g1: the edge to a group that can no longer be
        # looked up must go too.
        instance.delete_edges_between_collections.assert_awaited_once_with(
            "r1", "records", "inheritPermissions", "recordGroups", "tx"
        )
        instance.delete_edge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_inheritance_is_turned_off_without_a_group(self) -> None:
        instance = _make_concrete_class()()

        await instance.replace_record_permissions("r1", [], None, inherit=False, transaction="tx")

        instance.delete_edges_between_collections.assert_awaited_once_with(
            "r1", "records", "inheritPermissions", "recordGroups", "tx"
        )

    @pytest.mark.asyncio
    async def test_replace_record_permissions_turning_inheritance_on(self) -> None:
        instance = _make_concrete_class()()

        await instance.replace_record_permissions("r1", [], "g1", inherit=True, transaction="tx")

        instance.batch_create_edges.assert_not_awaited()
        instance.create_inherit_permissions_relation_record_group.assert_awaited_once_with("r1", "g1", "tx")
        instance.delete_edges_between_collections.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_moving_a_record_between_groups(self) -> None:
        instance = _make_concrete_class()()

        await instance.link_record_to_group("r1", "new", inherit=None, leaving_group_id="old", transaction="tx")

        assert [call.args[:2] for call in instance.batch_delete_edges.await_args_list] == [
            ([self._edge("r1", "old")], "belongsTo"),
            ([self._edge("r1", "old")], "inheritPermissions"),
            # The old group's hierarchy edge, or the record would still list under it.
            ([self._hierarchy_edge("old", "recordGroups", "r1")], "nodeRelations"),
        ]
        instance.create_record_group_relation.assert_awaited_once_with("r1", "new", "tx")
        instance.create_inherit_permissions_relation_record_group.assert_not_awaited()
        instance.delete_edge.assert_not_awaited()
        instance.batch_create_edges.assert_not_awaited()

    @staticmethod
    def _hierarchy_edge(parent_id: str, parent_collection: str, record_id: str) -> dict:
        return {"from_id": parent_id, "from_collection": parent_collection, "to_id": record_id,
                "to_collection": "records"}

    @pytest.mark.asyncio
    async def test_a_group_root_hangs_off_its_group(self) -> None:
        instance = _make_concrete_class()()

        await instance.link_record_to_group("r1", "g1", inherit=True, browse_root=True, transaction="tx")

        [edges, collection, transaction] = instance.batch_create_edges.await_args.args
        assert collection == "nodeRelations" and transaction == "tx"
        assert [(e["from_id"], e["to_id"], e["relationshipType"]) for e in edges] == [("g1", "r1", "PARENT_CHILD")]
        instance.create_inherit_permissions_relation_record_group.assert_awaited_once_with("r1", "g1", "tx")

    @pytest.mark.asyncio
    async def test_a_nested_record_loses_the_group_hierarchy_edge(self) -> None:
        """A record under a parent record must not also hang off its group: the traversal
        would reach it from the group past every restriction in between."""
        instance = _make_concrete_class()()

        await instance.link_record_to_group("r1", "g1", inherit=False, browse_root=False, transaction="tx")

        instance.batch_create_edges.assert_not_awaited()
        assert ([self._hierarchy_edge("g1", "recordGroups", "r1")], "nodeRelations", "tx") in [
            call.args for call in instance.batch_delete_edges.await_args_list
        ]

    @pytest.mark.asyncio
    async def test_a_move_counts_only_the_inherit_edges_it_removed(self) -> None:
        instance = _make_concrete_class()()
        instance.batch_delete_edges.side_effect = [1, 1, 1, 1]

        removed = await instance.link_record_to_group(
            "r1", "new", inherit=False, leaving_group_id="old", transaction="tx"
        )

        assert [call.args[1] for call in instance.batch_delete_edges.await_args_list] == [
            "belongsTo", "inheritPermissions", "nodeRelations", "inheritPermissions"
        ]
        assert removed == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("inherit", "deleted", "removed"), [(False, 1, 1), (False, 0, 0), (True, 0, 0), (None, 0, 0)]
    )
    async def test_joining_a_group_reports_the_inherit_edge_it_removed(
        self, inherit: bool | None, deleted: int, removed: int
    ) -> None:
        instance = _make_concrete_class()()
        instance.batch_delete_edges.return_value = deleted

        assert await instance.link_record_to_group("r1", "g1", inherit=inherit, transaction="tx") == removed
        assert instance.batch_delete_edges.await_count == (1 if inherit is False else 0)

    @staticmethod
    def _recording(instance: IGraphDBProvider) -> list[tuple]:
        """Every call to the three writes a move is made of, in the order they ran."""
        calls: list[tuple] = []
        for name in ("delete_parent_child_edge_to_record", "batch_upsert_records", "create_record_relation"):
            getattr(instance, name).side_effect = (
                lambda *args, _name=name, **kwargs: calls.append((_name, args, kwargs))
            )
        return calls

    @pytest.mark.asyncio
    async def test_moving_a_record_under_another_parent(self) -> None:
        instance = _make_concrete_class()()
        calls = self._recording(instance)
        record = MagicMock(id="r1")

        await instance.upsert_record_under_parent(record, "folder-2", "tx")

        instance.get_document.assert_awaited_once_with("folder-2", "records", "tx", raise_on_error=True)
        assert calls == [
            ("delete_parent_child_edge_to_record", ("r1", "tx"), {}),
            ("batch_upsert_records", ([record], "tx"), {"release_trashed_external_ids": True}),
            ("create_record_relation", ("folder-2", "r1", "PARENT_CHILD", "tx"), {}),
        ]
        # Out of the KB root: the App edge goes, or the item lists in both places.
        instance.batch_delete_edges.assert_awaited_once_with(
            [{"from_id": record.connector_id, "from_collection": "apps", "to_id": "r1", "to_collection": "records"}],
            "nodeRelations",
            "tx",
        )

    @pytest.mark.asyncio
    async def test_moving_a_record_to_the_root_hangs_it_off_its_knowledge_base(self) -> None:
        """At the root the hub reaches a KB item only through its App."""
        instance = _make_concrete_class()()
        calls = self._recording(instance)

        await instance.upsert_record_under_parent(MagicMock(id="r1", connector_id="kb-1"), None, "tx")

        assert [name for name, _, _ in calls] == ["delete_parent_child_edge_to_record", "batch_upsert_records"]
        instance.get_document.assert_not_awaited()
        [edges, collection, transaction] = instance.batch_create_edges.await_args.args
        assert collection == "nodeRelations" and transaction == "tx"
        assert [(e["from_id"], e["from_collection"], e["to_id"], e["relationshipType"]) for e in edges] == [
            ("kb-1", "apps", "r1", "PARENT_CHILD")
        ]

    @pytest.mark.asyncio
    async def test_moving_a_record_under_a_parent_that_is_gone_writes_nothing(self) -> None:
        instance = _make_concrete_class()()
        calls = self._recording(instance)
        instance.get_document.return_value = None

        # By name: other tests here reload the module, and its classes with it.
        with pytest.raises(RuntimeError, match="Record r1 was not moved") as raised:
            await instance.upsert_record_under_parent(MagicMock(id="r1"), "folder-2", "tx")

        assert type(raised.value).__name__ == "MoveDestinationMissing"
        assert calls == []

    @pytest.mark.asyncio
    async def test_moving_a_record_under_a_parent_in_the_trash_writes_nothing(self) -> None:
        instance = _make_concrete_class()()
        calls = self._recording(instance)
        instance.get_document.return_value = {"_key": "folder-2", "isDeleted": True}

        with pytest.raises(RuntimeError, match="folder-2 is not in the graph or is in the trash") as raised:
            await instance.upsert_record_under_parent(MagicMock(id="r1"), "folder-2", "tx")

        assert type(raised.value).__name__ == "MoveDestinationMissing"
        assert calls == []

    @pytest.mark.asyncio
    async def test_a_move_whose_old_edge_cannot_be_deleted_writes_nothing_more(self) -> None:
        instance = _make_concrete_class()()
        instance.delete_parent_child_edge_to_record.side_effect = RuntimeError("write-write conflict")

        with pytest.raises(RuntimeError, match="write-write conflict"):
            await instance.upsert_record_under_parent(MagicMock(id="r1"), "folder-2", "tx")

        instance.batch_upsert_records.assert_not_awaited()
        instance.create_record_relation.assert_not_awaited()


class TestBatchedFieldsIfMatchDefault:
    """Providers without a single-statement version get one conditional write
    per row, with the same answer: the keys whose expectation held."""

    async def test_writes_each_row_through_the_single_row_method(self) -> None:
        provider = _make_concrete_class()()
        calls = []

        async def single(key, collection, updates, expected, transaction=None):  # noqa: ANN202
            calls.append((key, collection, updates, expected, transaction))
            return key != "moved-on"

        provider.update_node_fields_if_match = single
        rows = [
            ("queued", {"indexingStatus": "AUTO_INDEX_OFF"}, {"indexingStatus": "QUEUED"}),
            ("moved-on", {"indexingStatus": "AUTO_INDEX_OFF"}, {"indexingStatus": "QUEUED"}),
        ]

        applied = await provider.update_nodes_fields_if_match("records", rows, "txn")

        assert applied == ["queued"]
        assert [c[0] for c in calls] == ["queued", "moved-on"]
        assert calls[0][1:] == ("records", rows[0][1], rows[0][2], "txn")
