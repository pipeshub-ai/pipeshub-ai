"""Wiring guard: a handler that changes who may read what moves the viewer-scope version.

The version is the only thing that makes a cached scope stale, so a new writer of team membership, users, apps or KB
permissions that forgets to move it leaves cached scopes wrong until the entry expires. These tests read the source
(like `tests/permissions/test_jira_wiring_guard.py`) and fail when a listed handler stops bumping, when an event is
added to the entity consumer without a decision, or when a KB change bumps every organisation.
"""

from __future__ import annotations

import ast
from pathlib import Path
from unittest.mock import MagicMock

import fakeredis

from app.services.cache import invalidation_hooks as hooks
from app.services.messaging.kafka.handlers import entity as entity_events
from app.services.permissions.cache import ViewerScopeCache
from tests.edition_overlay import extended
from tests.support.edition_defaults import (
    graph_provider_dirs_extra,
    permission_edge_delete_exemptions_extra,
)

APP = Path(__file__).resolve().parents[4] / "app"
# The graph providers hold the edge writers themselves; the guard is about the code outside them.
PROVIDER_DIRS = ("services/graph_db/", *graph_provider_dirs_extra())
BUMPS = {"notify_principals_changed", "notify_connector_permissions_changed", "notify_connector_sync_completed",
         "notify_kb_records_changed"}
# The processor's own helpers that call `notify_connector_permissions_changed` (checked by the test of `_access_changed`),
# and the team routes' wrapper of `notify_principals_changed`.
PROCESSOR_BUMPS = {"_access_changed", "_drop_access_after", "_principals_changed"}
# Entity events that change no one's access (an organisation appearing or being renamed).
# orgPurged: the org has been inactive since its delete, so erasing it changes no one's access.
NO_ACCESS_CHANGE = {"orgCreated", "orgUpdated", "orgPurged"}


def _tree(rel: str) -> ast.Module:
    return ast.parse((APP / rel).read_text())


def _calls(node: ast.AST) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            out.add(f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else "")
    return out


def _function(tree: ast.Module, name: str) -> ast.AsyncFunctionDef:
    return next(n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef) and n.name == name)


def test_every_team_write_route_bumps() -> None:
    tree = _tree("api/routes/entity.py")
    writers = [
        fn for fn in ast.walk(tree) if isinstance(fn, ast.AsyncFunctionDef)
        if any(isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in ("post", "put", "patch", "delete")
               and d.args and "team" in ast.unparse(d.args[0]) for d in fn.decorator_list)]
    assert {w.name for w in writers} >= {"create_team", "update_team", "delete_team"}
    assert [w.name for w in writers if not {"notify_principals_changed", "_principals_changed"} & _calls(w)] == []


def test_every_entity_event_decides_whether_it_bumps() -> None:
    tree = _tree("services/messaging/kafka/handlers/entity.py")
    dispatched = {c.value for n in ast.walk(_function(tree, "_dispatch")) if isinstance(n, ast.Compare)
                  for c in n.comparators if isinstance(c, ast.Constant) and isinstance(c.value, str)}
    assert dispatched, "the dispatcher moved: update this guard"
    assert dispatched - NO_ACCESS_CHANGE == set(entity_events.PRINCIPAL_EVENTS)
    assert "notify_principals_changed" in _calls(_function(tree, "process_event"))


async def test_a_principal_event_moves_the_version_and_an_org_event_does_not() -> None:
    client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer(), decode_responses=True)
    cache = ViewerScopeCache(lambda: client)
    hooks.init_viewer_scope_version(cache)
    try:
        service = entity_events.EntityEventService(MagicMock(), MagicMock(), MagicMock())

        async def handled(_event: str, _payload: dict) -> bool:
            return True

        service._dispatch = handled  # type: ignore[method-assign]
        before = await cache.version("org-1")
        assert before is not None
        for event in sorted(entity_events.PRINCIPAL_EVENTS):
            await service.process_event(event, {"orgId": "org-1"})
        after = await cache.version("org-1")
        assert after == before + len(entity_events.PRINCIPAL_EVENTS)
        await service.process_event("orgCreated", {"orgId": "org-1"})
        assert await cache.version("org-1") == after
        await service.process_event("userDeleted", {"orgId": "org-2"})
        assert await cache.version("org-1") == after  # another organisation's event leaves this one alone
    finally:
        hooks.reset_viewer_scope_version()


def test_no_kb_change_bumps_every_organisation() -> None:
    """`notify_kb_records_changed(kb_id)` with no organisation moves the global counter, which drops every
    organisation's cached scopes and structure."""
    bare: list[str] = []
    for path in APP.rglob("*.py"):
        if path.name == "invalidation_hooks.py":
            continue
        source = path.read_text(encoding="utf-8-sig")
        if "notify_kb_records_changed" not in source:
            continue
        bare.extend(
            f"{path.relative_to(APP)}:{n.lineno}" for n in ast.walk(ast.parse(source))
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "notify_kb_records_changed"
            and len(n.args) + len(n.keywords) < 2)
    assert bare == []


def test_connector_permission_writes_still_bump_through_the_hook() -> None:
    tree = _tree("connectors/core/base/data_processor/data_source_entities_processor.py")
    assert "notify_connector_permissions_changed" in _calls(_function(tree, "_access_changed"))
    assert BUMPS & _calls(_function(tree, "_access_changed"))


# Writers of PERMISSION / USER_APP_RELATION edges outside the graph providers and the connector processor (whose
# `_access_changed` is checked above). Each must call a bump. Artifact unshare narrows access; the connector
# creator's group only widens it, and is listed so the list is complete.
LISTED_WRITERS = {
    "services/artifact_registry/sharing.py": "unshare",
    "connectors/core/base/connector/connector_service.py": "ensure_connector_group_permission",
}


def _enclosing_functions(tree: ast.Module) -> list[ast.AsyncFunctionDef | ast.FunctionDef]:
    return [n for n in ast.walk(tree) if isinstance(n, ast.AsyncFunctionDef | ast.FunctionDef)]


def test_listed_permission_writers_bump() -> None:
    for rel, name in LISTED_WRITERS.items():
        fn = _function(_tree(rel), name)
        assert "notify_principals_changed" in _calls(fn), f"{rel}::{name} writes permission edges and must bump"


DELETE_CALLS = {"batch_delete_edges", "delete_edge", "delete_edges_from", "delete_edges_to",
                "delete_edges_by_relationship_types", "delete_edges_to_groups", "delete_edges_between_collections"}
# Provider methods that remove edges or nodes people read through (a connector with its apps, a group, a role, a record
# group, a team's or a knowledge base's members): every caller outside the providers is flagged like a direct edge delete.
COMPOUND_DELETES = {"delete_connector_instance", "delete_user_group_by_id", "remove_user_access_to_connector",
                    "remove_grants_on_records_owned_by",
                    "remove_kb_permission", "delete_team_member_edges", "delete_all_team_permissions", "delete_kb_hub_app",
                    "reap_stale_external_app_relations"}
# `delete_nodes_and_edges` and `delete_node_if_match` (which also removes every edge of the node) are flagged when
# they remove nodes that hold or carry access.
NODE_DELETES = ("delete_nodes_and_edges", "delete_node_if_match", "delete_nodes_if")
ACCESS_NODE_COLLECTIONS = ("GROUPS", "ROLES", "RECORD_GROUPS", "APPS", "TEAMS")
SYNC = "connector writer: its sync end (`notify_connector_sync_completed`) or the permission hook (`_access_changed`) bumps"
STORE = "pass-through wrapper of the data store: its callers are listed or bump"
AGENT = "agent and skill edges, not records: no viewer scope reads them"
SOURCE = "a push to a custom source: the writer drops the source's cached access (`drop_access`) after its transaction"
# function -> why it may delete PERMISSION / USER_APP_RELATION edges, or edges in a collection the call does not name
# with a literal, without bumping itself. An entry that no longer matches a flagged function fails the test.
NO_BUMP = {
    "agents/agent_loop/skills/graph_store.py::_sync_relation_edges": AGENT,
    "agents/agent_loop/skills/graph_store.py::remove_candidate": "a learning-loop candidate, which holds no edges",
    "modules/agents/service/agent_service.py::_update": "agent sharing edges, not records: no viewer scope reads them",
    "connectors/core/base/data_processor/data_source_entities_processor.py::_drop_shared_groups": SYNC,
    "connectors/core/base/data_processor/data_source_entities_processor.py::drop_withdrawn_grants":
        "grants of withdrawn source accounts only: the withdrawal dropped cached access, and every reader leaves such an account out",
    "connectors/core/sync/shares_outside_window.py::settle_shares_outside_window": SYNC,
    "connectors/core/registry/connector_registry.py::discard_connector_instance":
        "takes back an instance its own create just wrote: it holds no permission edge yet and the create never bumped",
    "connectors/core/base/data_processor/pr_links.py::write_modifies":
        "replaces a PR's MODIFIES links to the code files it changed: record links, not permission edges",
    "connectors/core/base/data_processor/data_source_entities_processor.py::_drop_stale_group_parents": SYNC,
    "connectors/core/base/data_store/graph_data_store.py::batch_delete_edges": STORE,
    "connectors/core/base/data_store/graph_data_store.py::delete_edge": STORE,
    "connectors/core/base/data_store/graph_data_store.py::delete_edges_between_collections": STORE,
    "connectors/core/base/data_store/graph_data_store.py::delete_edges_by_relationship_types": STORE,
    "connectors/core/base/data_store/graph_data_store.py::delete_edges_from": STORE,
    "connectors/core/base/data_store/graph_data_store.py::delete_edges_to": STORE,
    "connectors/core/base/data_store/graph_data_store.py::delete_edges_to_groups": STORE,
    "connectors/core/base/data_store/graph_data_store.py::delete_inherit_permissions_relation_record": STORE,
    "agents/agent_loop/skills/graph_store.py::delete_skill": AGENT,
    "agents/agent_loop/skills/graph_store.py::create_skill": AGENT,  # undoes its own insert when its edges fail
    "agents/agent_purge.py::purge_agent": AGENT,
    "agents/agent_purge.py::purge_template": AGENT,
    "agents/knowledge_cleanup.py::_drop_one": AGENT,
    "connectors/services/late_write_sweep.py::_delete_late_nodes":
        "the groups and roles a late sync wrote for a connector that is gone: what they gave access to went with it",
    "connectors/services/late_write_sweep.py::_delete_link_state": "the link reconciler's note about a connector that is gone: no grant",
    "services/janitor/tasks/crm_orphans.py::sweep_page":
        "the CRM links of people and accounts nothing uses any more: no access query reads them, and a node that holds a grant stays",
    "connectors/sources/salesforce/people_companies.py::place":
        "the links of an account's company to the organisation and to its record group: no access query reads them",
    "connectors/sources/salesforce/people_companies.py::_unlink":
        "the CRM links of a contact or a lead: no access query reads them, and what was granted to the person stays",
    "agents/agent_loop/skills/graph_store.py::_erase_skill": AGENT,
    "agents/agent_loop/skills/graph_store.py::erase_skill_author": AGENT,
    "agents/agent_loop/skills/graph_store.py::move_skills": AGENT,
    "agents/agent_loop/skills/graph_store.py::move_edges": AGENT,
    "services/principal_lifecycle/project_access.py::write": "the write of `end_project_file_access`, which bumps after the commit",
    "services/principal_lifecycle/user_transfer.py::_move_owner_edge": (
        "a deleted user's ownership moving to an heir, in the userDeleted and userPurged handlers: process_event bumps after them"
    ),
    "services/principal_lifecycle/user_transfer.py::drop_membership": "a membership, of a removed person during the hand-over; `give_back_handover` bumps for them and for the heir",
    "services/principal_lifecycle/user_handover.py::write": "the writes of `_give_back_team`, which bumps after the commit, and `give_back_item`",
    "services/principal_lifecycle/user_handover.py::give_back_item": "its callers bump once the items are back, or when one failed: `give_back_handover`, and `give_to_project_owner` of the operator command",
    "scripts/leftover_memberships.py::write": "an operator's removal of a leftover membership: `remove` bumps after the commit, and when it failed",
    **{f"connectors/sources/custom_source/graph_writes.py::{f}": SOURCE for f in (
        "_drop", "_put_links", "_put_people", "change_access", "cut_children", "put_item", "remove_nodes")},
    "connectors/sources/custom_source/doors.py::_remove":
        "grants of a node just closed or of a pen (nobody reads through them), or `_take_back`, which drops the source's cached access",
    "connectors/sources/custom_source/doors.py::settle_pen": "`_drop_all` drops the cached access of every source it moved a grant of",
    "connectors/sources/custom_source/doors.py::drop": "deletes a pen with no grant left: no account reads through a pen",
    **{f"connectors/sources/custom_source/doors.py::{f}": "the user node of a removed account, with no grant left; process_event bumps after the purge"
       for f in ("remove", "work")},
    # The harness's versioned agents (update_agent writes through the draft).
    "harness/knowledge/directory.py::_erase": (
        "publication edges of a container being deleted or an org being erased; no viewer scope reads publications "
        "(retrieval reads them on every search)"
    ),
    "api/routes/chatbot.py::_rollback_attachment_records":
        "rolls back attachment records the same request just created: nothing could have been cached for them",
    "api/routes/entity.py::write_update": "update_team's write block; update_team itself bumps after it",
    "connectors/core/base/data_store/graph_data_store.py::delete_nodes_and_edges": STORE,
    "connectors/core/base/data_store/graph_data_store.py::delete_user_group_by_id": STORE,
    "connectors/core/base/data_store/graph_data_store.py::reap_stale_external_app_relations": STORE,
    "connectors/core/base/data_store/graph_data_store.py::remove_user_access_to_connector": STORE,

    "connectors/core/base/data_store/graph_data_store.py::remove_grants_on_records_owned_by": STORE,
    "migrations/kb_apps_migration.py::_migrate_org":
        "one-off startup migration of legacy knowledge bases; a scope cached before it expires with its entry TTL",
    "scripts/connector_deletion_integration_test.py::run_deletion_test": "a manual test script, not run by a service",
    "ee/permission_sync/bookstack.py::_handle_user_upsert_event": SYNC,
    "ee/permission_sync/bookstack.py::_withdraw_user_roles": SYNC,
    "connectors/sources/microsoft/outlook/connector.py::_stop_unlisted_folders_inheriting": SYNC,
    "connectors/sources/notion/connector.py::_remove_departed_workspace_users": SYNC,
    "connectors/sources/notion/connector.py::remove_leavers": SYNC,
    "ee/permission_sync/salesforce.py::write_permissions": "connector writer: the sync bumps for the orgs it narrowed",
    "migrations/nextcloud_user_app_edges_migration.py::migrate":
        "one-off startup repair of a connector's user edges; a scope cached before it expires with its entry TTL",
    "migrations/nextcloud_user_app_edges_migration.py::migrate_org":
        "one-off startup repair of a connector's user edges; a scope cached before it expires with its entry TTL",
    "modules/transformers/edge_reconciler.py::reconcile": "record enrichment edges (topics, entities), not permissions",
    "modules/transformers/graphdb.py::_apply_edges": "record enrichment edges (topics, entities), not permissions",
    **permission_edge_delete_exemptions_extra(),
}


def _in_a_provider(rel: str) -> bool:
    """A graph provider's module: under ``services/graph_db/``, here or in a package that subclasses the providers."""
    return rel.startswith("services/graph_db/") or "/services/graph_db/" in rel


def _flagged_delete_functions() -> dict[str, bool]:
    """Functions outside the graph providers that call an edge delete on PERMISSION or USER_APP_RELATION, or with a
    collection that is not a `CollectionNames.X` literal (a variable could be either). Value: whether it bumps."""
    flagged: dict[str, bool] = {}
    for path in APP.rglob("*.py"):
        rel = str(path.relative_to(APP))
        if _in_a_provider(rel) or rel.startswith(PROVIDER_DIRS):
            continue
        source = path.read_text(encoding="utf-8-sig")
        if not any(name in source for name in (*DELETE_CALLS, *COMPOUND_DELETES, *NODE_DELETES)):
            continue
        for fn in _enclosing_functions(ast.parse(source)):
            for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
                text = ast.unparse(call)
                if call.func.attr in DELETE_CALLS:
                    hit = "PERMISSION" in text or "USER_APP_RELATION" in text or "CollectionNames." not in text
                elif call.func.attr in COMPOUND_DELETES:
                    receiver = ast.unparse(call.func.value)
                    hit = any(w in receiver for w in ("graph", "store", "provider"))     # not a service in front of it
                elif call.func.attr in NODE_DELETES:
                    hit = any(f"CollectionNames.{c}." in text for c in ACCESS_NODE_COLLECTIONS) or "CollectionNames." not in text
                else:
                    continue
                if hit:
                    flagged[f"{rel}::{fn.name}"] = bool((BUMPS | PROCESSOR_BUMPS) & _calls(fn))
    return flagged


def test_every_permission_edge_delete_outside_the_providers_bumps_or_is_listed_with_a_reason() -> None:
    flagged = _flagged_delete_functions()
    # An edition overlay's entries (``tests/edition_overlay.py``, ``permission_writers.json``) are listed too.
    listed = extended(NO_BUMP, "permission_writers", "no_bump")
    unlisted = sorted(k for k, bumps in flagged.items() if not bumps and k not in listed)
    assert unlisted == [], f"bump (notify_principals_changed) or list with a reason in NO_BUMP: {unlisted}"
    stale = sorted(k for k in listed if k not in flagged or flagged[k])
    assert stale == [], f"stale NO_BUMP entries (not flagged any more, or they bump now): {stale}"


# Edge creators: a new grant widens access, and a cached scope from before it under-admits until the entry expires.
CREATE_CALLS = {"batch_create_edges", "create_edge", "create_edges", "batch_upsert_edges"}


def _flagged_create_functions() -> dict[str, bool]:
    """Functions outside the graph providers that create PERMISSION or USER_APP_RELATION edges, or edges into a
    collection that is not a `CollectionNames.X` literal. Value: whether it bumps."""
    flagged: dict[str, bool] = {}
    for path in APP.rglob("*.py"):
        rel = str(path.relative_to(APP))
        if (
            _in_a_provider(rel)
            or rel.startswith(PROVIDER_DIRS)
            or not any(name in (source := path.read_text(encoding="utf-8-sig")) for name in CREATE_CALLS)
        ):
            continue
        for fn in _enclosing_functions(ast.parse(source)):
            for call in (n for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)):
                text = ast.unparse(call)
                if call.func.attr in CREATE_CALLS and ("PERMISSION" in text or "USER_APP_RELATION" in text):
                    flagged[f"{rel}::{fn.name}"] = bool((BUMPS | PROCESSOR_BUMPS) & _calls(fn))
    return flagged


# function -> why it may create a grant without bumping itself.
NEW_RECORD = "owner edge of a record or artifact created in the same request: nothing could have been cached for it"
HELPER = "helper: every route or method that calls it bumps (checked by the guard on its callers)"
CREATE_NO_BUMP = {
    "agents/agent_loop/skills/graph_store.py::_create_owner_permission_edge": AGENT,
    "agents/agent_loop/skills/graph_store.py::move_skills": AGENT,
    "agents/agent_loop/skills/graph_store.py::move_edges": AGENT,
    "services/principal_lifecycle/user_transfer.py::_move_owner_edge": (
        "a deleted user's ownership moving to an heir, in the userDeleted and userPurged handlers: process_event bumps after them"
    ),
    "services/principal_lifecycle/user_handover.py::write": "the writes of `_give_back_team`, which bumps after the commit, and `give_back_item`",
    "services/principal_lifecycle/user_handover.py::give_back_item": "its callers bump once the items are back, or when one failed: `give_back_handover`, and `give_to_project_owner` of the operator command",
    "services/principal_lifecycle/user_transfer.py::_give_team": "a deleted user's team going to an heir: `transfer_user_ownership` bumps after the commit",
    "services/principal_lifecycle/user_transfer.py::write": "the writes of `_give_team`, after which `transfer_user_ownership` bumps, and `_move_item`: process_event bumps after them",
    "api/routes/agent.py::clone_agent_template": AGENT,
    "api/routes/agent.py::create_agent_template": AGENT,
    "modules/agents/service/agent_service.py::_create_once": AGENT,
    "modules/agents/service/agent_service.py::open_agent": AGENT,
    "modules/agents/service/agent_service.py::_update": AGENT,
    "modules/agents/service/agent_service.py::write_agent": AGENT,
    "services/chat_attachments/uploads.py::write_attachment_graph": NEW_RECORD,
    "api/routes/entity.py::write_team": HELPER,
    "api/routes/entity.py::write_update": HELPER,
    "services/artifact_registry/versioning.py::create": NEW_RECORD,
    "services/artifact_registry/versioning.py::create_from_existing_document": NEW_RECORD,
    "connectors/sources/localKB/handlers/kb_service.py::write_kb": HELPER,
    "ee/permission_sync/salesforce.py::write_permissions": SYNC,
    "connectors/sources/custom_source/graph_writes.py::change_access": SOURCE,
    **{f"connectors/sources/custom_source/doors.py::{f}": "`settle_pen` drops the cached access of every source it moved a grant of"
       for f in ("page", "settle_pen")},
    **{f"connectors/core/base/data_processor/data_source_entities_processor.py::{f}": SYNC for f in (
        "_give_every_copy_all_stored_members", "_link_kb_record_to_app", "_write_permission_edges",
        "migrate_group_permissions_to_user", "upsert_permission_edge")},
    **{f"connectors/core/base/data_store/graph_data_store.py::{f}": STORE for f in (
        "batch_upsert_record_group_permissions", "create_inherit_permissions_relation_record",
        "create_user_group_membership")},
}


def test_every_grant_creator_outside_the_providers_bumps_or_is_listed_with_a_reason() -> None:
    flagged = _flagged_create_functions()
    listed = extended(CREATE_NO_BUMP, "permission_writers", "create_no_bump")
    unlisted = sorted(k for k, bumps in flagged.items() if not bumps and k not in listed)
    assert unlisted == [], f"bump (notify_principals_changed) or list with a reason in CREATE_NO_BUMP: {unlisted}"
    stale = sorted(k for k in listed if k not in flagged or flagged[k])
    assert stale == [], f"stale CREATE_NO_BUMP entries: {stale}"


def test_the_share_and_knowledge_base_create_writers_are_flagged_and_bump() -> None:
    flagged = _flagged_create_functions()
    for key in ("services/artifact_registry/sharing.py::share", "connectors/sources/localKB/handlers/kb_service.py::create_knowledge_base",
                "api/routes/chatbot.py::_grant_reader_permissions"):
        assert flagged.get(key) is True, key


def test_a_handler_bumps_before_the_cleanup_that_follows_its_write() -> None:
    """A disabled app or deleted user must not be served from a scope read before the change while cleanup runs."""
    tree = _tree("services/messaging/kafka/handlers/entity.py")
    for name, cleanup in (("_handle_org_deleted", "_remove_mcp_data"), ("_handle_user_deleted", "_remove_mcp_data"), ("_handle_app_disabled", "request_stop_by_prefix")):
        calls = sorted((n.lineno, n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", ""))
                       for n in ast.walk(_function(tree, name)) if isinstance(n, ast.Call))
        order = [c for _, c in calls]
        assert order.index("notify_principals_changed") < order.index(cleanup), name
        if name == "_handle_app_disabled":
            # Moves no person's epoch (the event names none), so the connector's epoch must move for the epoch-keyed caches.
            assert order.index("notify_connector_permissions_changed") < order.index(cleanup), name


def test_the_webhook_group_member_writer_moves_the_version() -> None:
    """It runs outside a sync, so no sync-end bump follows it; a served search would otherwise hide what the new member may read until the entry expires."""
    tree = _tree("connectors/core/base/data_processor/data_source_entities_processor.py")
    assert PROCESSOR_BUMPS & _calls(_function(tree, "on_user_group_member_added"))
