"""A user lookup made for a known organisation is bound to it.

A caller that knows the organisation it acts for passes it (``org_id=``, or the ``**user_lookup_scope(org_id)``
spread), so it reads that organisation's user. Covered here:

* a source scan of ``app/``: every ``get_user_by_user_id`` / ``get_caller_user`` call made in a function that has an
  organisation in scope passes it, and the callers that pass it today keep doing so;
* the handlers and stores that forward the organisation do so, and leave a call without one as it was;
* connectors and stores read a user in the organisation they serve: the right organisation finds it, another does not.
"""

from __future__ import annotations

import ast
import functools
import inspect
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from unittest.mock import AsyncMock, MagicMock

import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

USER_ID = "ext-user-1"
ORG_B = "org-b"

_APP = Path(__file__).resolve().parents[4] / "app"
_LOOKUPS = {"get_user_by_user_id", "get_caller_user"}
_ORG_NAMES = {"org_id", "orgId", "organization_id"}
# An ``Actor`` carries the organisation as ``actor.org_id``; a connector's entities processor as ``.org_id``.
_ORG_CARRIERS = {"actor", "data_entities_processor"}
# ``current_org_id()``: the organisation bound to the running request or job.
_ORG_READERS = {"current_org_id"}
# A connector's creator (``self.created_by``) is a user of the connector's organisation.
_ORG_BOUND_USER_IDS = {"created_by"}

# Takes ``org_id`` as an optional argument and branches on it: the call without one keeps its old shape, the other passes it
# (``_SCOPED_LOOKUP_CALLERS`` pins that it still does).
_OPTIONAL_ORG_WRAPPERS = {("utils/user_lookup.py", "get_user_or_503")}

# Every caller below passes the organisation today. The set may grow, never shrink: a caller that stops scoping its
# lookup fails here even when the organisation is no longer named anywhere else in the function. (Two postgres callers left it for
# ``identity.user_doc_in(tx, org, user_id)``, whose org is a required argument: entity_access.get_entity_access_context and
# permissions.get_accessible_containers.)
_SCOPED_LOOKUP_CALLERS = frozenset(
    {
        ('agents/actions/knowledge_graph/ops/scope.py', '_catalog_fallback'),
        ('agents/agent_loop/skills/manager_factory.py', 'run_user_key'),
        ('agents/chat_modes/setup.py', 'fetch_available_connectors'),
        ('api/routes/agent.py', '_service_agent_knowledge_user_id'),
        ('api/routes/agent.py', 'get_assistant_agent'),
        ('api/routes/ai_models_registry.py', 'preview_identity_forwarding'),
        ('api/routes/chatbot.py', '_attachment_caller'),
        ('api/routes/chatbot.py', '_load_user_doc'),
        ('api/routes/chatbot.py', '_user_doc'),
        ('api/routes/chatbot.py', 'readable_for_reader'),
        ('api/routes/control_plane_drivers.py', 'user_teams'),
        ('api/routes/skills.py', '_author_user'),
        ('api/routes/skills.py', 'command_provenance'),
        ('connectors/core/base/connector/connector_service.py', '_load_creator_email'),
        ('connectors/core/base/data_processor/data_source_entities_processor.py', '_authenticator'),
        ('connectors/core/base/data_processor/data_source_entities_processor.py', 'get_connector_creator'),
        ('connectors/core/base/data_processor/data_source_entities_processor.py', 'get_user_by_user_id'),
        ('connectors/core/base/data_store/graph_data_store.py', 'get_user_by_user_id'),
        ('connectors/sources/atlassian/confluence_datacenter_personal/connector.py', 'run_sync'),
        ('connectors/sources/atlassian/jira_cloud_personal/connector.py', 'run_sync'),
        ('connectors/sources/atlassian/jira_data_center/connector.py', 'init'),
        ('connectors/sources/atlassian/jira_data_center_personal/connector.py', 'run_sync'),
        ('connectors/sources/azure_blob/connector.py', 'run_sync'),
        ('connectors/sources/azure_files/connector.py', 'run_sync'),
        ('connectors/sources/cifs/connector.py', '_ensure_scope_edges'),
        ('connectors/sources/demo/connector.py', '_installer_app_user'),
        ('connectors/sources/github_teams/connector.py', '_resolve_creator_identity'),
        ('connectors/sources/google/common/impersonation.py', 'resolve_explicit_user'),
        ('connectors/sources/google_cloud_storage/connector.py', 'run_sync'),
        ('connectors/sources/localKB/api/kb_router.py', 'update_record'),
        ('connectors/sources/localKB/handlers/kb_service.py', '_record_edit_context'),
        ('connectors/sources/localKB/handlers/kb_service.py', '_resolve_user_and_kb_access'),
        ('connectors/sources/localKB/handlers/kb_service.py', '_resolve_user_ids_to_graph_keys'),
        ('connectors/sources/localKB/handlers/kb_service.py', '_teams_not_in_requester_org'),
        ('connectors/sources/localKB/handlers/kb_service.py', 'create_knowledge_base'),
        ('connectors/sources/localKB/handlers/kb_service.py', 'list_user_knowledge_bases'),
        ('connectors/sources/localKB/handlers/kb_service.py', 'remove_kb_permission'),
        ('connectors/sources/localKB/handlers/kb_service.py', 'update_kb_permission'),
        ('connectors/sources/localKB/handlers/knowledge_hub_service.py', '_resolve_user'),
        ('connectors/sources/local_folder/connector.py', '_owner_and_group'),
        ('connectors/sources/local_fs/connector.py', '_ensure_owner_and_record_group'),
        ('connectors/sources/mariadb/connector.py', '_create_app_users'),
        ('connectors/sources/notion/connector.py', '_connect_through_connector_sign_in'),
        ('connectors/sources/notion/connector.py', '_run_per_user_sync'),
        ('connectors/sources/notion/connector.py', '_send_due_reminders'),
        ('connectors/sources/notion/connector.py', '_withdraw_stale_connections'),
        ('connectors/sources/postgres/connector.py', '_create_app_users'),
        ('connectors/sources/rss/connector.py', 'run_sync'),
        ('connectors/sources/s3/base_connector.py', '_load_creator'),
        ('connectors/sources/smb/connector.py', '_ensure_scope_edges'),
        ('connectors/sources/snowflake/connector.py', '_ensure_scope_app_edges'),
        ('connectors/sources/web/connector.py', 'run_sync'),
        ('harness/knowledge/read_gate.py', '_readable'),
        ('harness/knowledge/service.py', '_user_key'),
        ('harness/knowledge/service.py', 'principal'),
        ('modules/agents/knowledge_scope.py', 'admit_caller_project_collections'),
        ('modules/agents/service/builders.py', '_resolve_service_account_binding'),
        ('modules/retrieval/retrieval_service.py', '_get_user_cached'),
        ('modules/retrieval/selection_scope.py', 'resolve_user_key'),
        ('services/artifact_registry/access.py', 'resolve_user_key'),
        ('services/artifact_registry/gallery.py', '_resolve_user_key'),
        ('services/artifact_registry/sharing.py', '_notify'),
        ('services/artifact_registry/sharing.py', '_resolve_targets'),
        ('services/artifact_registry/sharing.py', 'unshare'),
        ('services/graph_db/arango/arango_http_provider.py', '_get_user_app_ids'),
        ('services/graph_db/arango/arango_http_provider.py', '_validate_folder_creation'),
        ('services/graph_db/arango/arango_http_provider.py', '_validate_upload_context'),
        ('services/graph_db/arango/arango_http_provider.py', 'apply_verified_user_email'),
        ('services/graph_db/arango/arango_http_provider.py', 'check_record_access_with_details'),
        ('services/graph_db/arango/arango_http_provider.py', 'delete_gmail_record'),
        ('services/graph_db/arango/arango_http_provider.py', 'delete_google_drive_record'),
        ('services/graph_db/arango/arango_http_provider.py', 'delete_knowledge_base_record'),
        ('services/graph_db/arango/arango_http_provider.py', 'delete_local_fs_record'),
        ('services/graph_db/arango/arango_http_provider.py', 'delete_outlook_record'),
        ('services/graph_db/arango/arango_http_provider.py', 'get_accessible_connector_types'),
        ('services/graph_db/arango/arango_http_provider.py', 'get_accessible_containers'),
        ('services/graph_db/arango/arango_http_provider.py', 'get_app_creator_user'),
        ('services/graph_db/arango/arango_http_provider.py', 'reindex_record_group_records'),
        ('services/graph_db/arango/arango_http_provider.py', 'reindex_single_record'),
        ('services/graph_db/interface/graph_db_provider.py', 'filter_accessible_record_ids'),
        ('services/graph_db/interface/graph_db_provider.py', 'filter_accessible_virtual_record_ids'),
        ('services/graph_db/interface/graph_db_provider.py', 'get_ref_access'),
        ('services/graph_db/neo4j/neo4j_provider.py', '_asking_user'),
        ('services/graph_db/neo4j/neo4j_provider.py', '_get_accessible_containers'),
        ('services/graph_db/neo4j/neo4j_provider.py', '_validate_folder_creation'),
        ('services/graph_db/neo4j/neo4j_provider.py', '_validate_upload_context'),
        ('services/graph_db/neo4j/neo4j_provider.py', 'apply_verified_user_email'),
        ('services/graph_db/neo4j/neo4j_provider.py', 'delete_record'),
        ('services/graph_db/neo4j/neo4j_provider.py', 'get_accessible_connector_types'),
        ('services/graph_db/neo4j/neo4j_provider.py', 'get_app_creator_user'),
        ('services/graph_db/neo4j/neo4j_provider.py', 'reindex_record_group_records'),
        ('services/graph_db/neo4j/neo4j_provider.py', 'reindex_single_record'),
        ('services/graph_db/neo4j/neo4j_provider.py', 'update_agent_permission'),
        ('services/graph_db/postgres/delete.py', '_refuse_without_delete_role'),
        ('services/graph_db/postgres/delete.py', 'delete_record'),
        ('services/graph_db/postgres/identity.py', 'get_app_creator_user'),
        ('services/graph_db/postgres/kb.py', '_kb_writer'),
        ('services/graph_db/postgres/permissions.py', 'check_record_access_with_details'),
        ('services/graph_db/postgres/permissions.py', 'get_accessible_connector_types'),
        ('services/graph_db/postgres/permissions.py', '_accessible_records'),
        ('services/graph_db/postgres/trash.py', 'reindex_record_group_records'),
        ('services/graph_db/postgres/trash.py', 'reindex_single_record'),
        ('services/messaging/kafka/handlers/entity.py', '_after_user_deactivated'),
        ('services/messaging/kafka/handlers/entity.py', '_deleted_user_key'),
        ('services/messaging/kafka/handlers/entity.py', '_handle_user_added'),
        ('services/messaging/kafka/handlers/entity.py', '_handle_user_updated'),
        ('services/principal_lifecycle/user_transfer.py', 'transfer_user_ownership'),
        ('utils/cache_helpers.py', 'get_cached_user_info'),
        ('utils/chat_helpers.py', 'accessible_node_names'),
        ('utils/fetch_full_record.py', '_read_viewer_email'),
        ('utils/fetch_slack_thread.py', 'resolve_user_key'),
        ('utils/pattern_match.py', '_viewer_email_for'),
        ('utils/user_lookup.py', 'get_caller_user'),
        ('utils/user_lookup.py', 'get_user_or_503'),
    }
)


def _names_an_org(node: ast.AST) -> bool:
    """A local, argument or attribute (``org_id``, ``self.org_id``, ``actor.org_id``,
    ``self.data_entities_processor``), a payload key (``payload["orgId"]``, ``user.get("orgId")``) or a read of the
    bound organisation (``current_org_id()``) that carries an organisation."""
    if isinstance(node, ast.Call) and (getattr(node.func, "id", None) or getattr(node.func, "attr", None)) in _ORG_READERS:
        return True
    if isinstance(node, ast.arg | ast.Attribute | ast.Name):
        name = getattr(node, "arg", None) or getattr(node, "attr", None) or getattr(node, "id", None)
        return name in _ORG_NAMES | _ORG_CARRIERS
    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value in _ORG_NAMES
    if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "get" and node.args:
        return isinstance(node.args[0], ast.Constant) and node.args[0].value in _ORG_NAMES
    return False


# Builds the keyword arguments that bind a lookup to an organisation (``{"org_id": org_id}``, or nothing without one).
_SCOPE_BUILDERS = {"user_lookup_scope"}


def _supplies_org(fn: ast.AST, value: ast.expr) -> bool:
    """A ``**`` spread that can pass ``org_id``: a dict with that key, a conditional with such a branch, a scope builder's
    result, or a name the function assigns such a value to, fills with ``name.update(org_id=...)`` or
    ``name["org_id"] = ...``. ``**{}`` or ``**{"raise_on_error": True}`` passes no organisation."""
    if isinstance(value, ast.Dict):
        # ``{"org_id": None}`` is ``org_id=None``: the unscoped lookup, spelled out.
        return any(isinstance(k, ast.Constant) and k.value == "org_id" and not (isinstance(v, ast.Constant) and v.value is None)
                   for k, v in zip(value.keys, value.values))
    if isinstance(value, ast.IfExp):
        return _supplies_org(fn, value.body) or _supplies_org(fn, value.orelse)
    if isinstance(value, ast.Call):
        return (getattr(value.func, "id", None) or getattr(value.func, "attr", None)) in _SCOPE_BUILDERS
    if isinstance(value, ast.Name):
        for n in ast.walk(fn):
            if isinstance(n, ast.Assign):
                for t in n.targets:
                    if isinstance(t, ast.Name) and t.id == value.id and _supplies_org(fn, n.value):
                        return True
                    if (isinstance(t, ast.Subscript) and isinstance(t.value, ast.Name) and t.value.id == value.id
                            and isinstance(t.slice, ast.Constant) and t.slice.value == "org_id"):
                        return True
            if (isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "update"
                    and isinstance(n.func.value, ast.Name) and n.func.value.id == value.id
                    and any(k.arg == "org_id" for k in n.keywords)):
                return True
    return False


def _scopes_the_lookup(fn: ast.AST, call: ast.Call) -> bool:
    for keyword in call.keywords:
        if keyword.arg == "org_id":
            # ``org_id=None`` is the unscoped lookup, spelled out.
            if not (isinstance(keyword.value, ast.Constant) and keyword.value.value is None):
                return True
        elif keyword.arg is None and _supplies_org(fn, keyword.value):
            return True  # ``**scope``: the optional spread of a caller that keeps its old call shape
    return False


def _looks_up_an_org_bound_user(call: ast.Call) -> bool:
    """``get_user_by_user_id(self.created_by)``: the user id itself belongs to a known organisation."""
    user_ids = [*call.args, *(k.value for k in call.keywords if k.arg == "user_id")]
    return any(isinstance(arg, ast.Attribute) and arg.attr in _ORG_BOUND_USER_IDS for arg in user_ids)


class _Function(NamedTuple):
    name: str
    names_an_org: bool
    lookups: tuple[tuple[int, bool], ...]  # (line, passes the organisation) of each lookup, nested functions included


@functools.cache
def _functions(text: str) -> tuple[_Function, ...]:
    """Every function of a module, from one walk. Cached by the source text so the scans share the parse."""
    found: list[tuple[ast.AST, list]] = []
    todo: list[tuple[ast.AST, tuple[list, ...]]] = [(ast.parse(text), ())]
    while todo:
        node, enclosing = todo.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            entry: list = [node.name, False, []]
            found.append((node, entry))
            enclosing = (*enclosing, entry)
        if enclosing and _names_an_org(node):
            for entry in enclosing:
                entry[1] = True
        if enclosing and isinstance(node, ast.Call):
            called = getattr(node.func, "attr", None) or getattr(node.func, "id", "")
            if called in _LOOKUPS:
                for entry in enclosing:
                    entry[2].append(node)
                if _looks_up_an_org_bound_user(node):
                    for entry in enclosing:
                        entry[1] = True
        todo.extend((child, enclosing) for child in ast.iter_child_nodes(node))
    return tuple(
        _Function(name, org, tuple((call.lineno, _scopes_the_lookup(fn, call)) for call in calls))
        for fn, (name, org, calls) in found
    )


def _modules_with_a_lookup() -> list[tuple[str, tuple[_Function, ...]]]:
    """The modules of ``app/`` that spell a lookup's name, with their functions."""
    found = []
    for path in sorted(_APP.rglob("*.py")):
        text = path.read_text(encoding="utf-8-sig")
        if any(name in text for name in _LOOKUPS):
            found.append((path.relative_to(_APP).as_posix(), _functions(text)))
    return found


def _scoped_lookup_callers() -> set[tuple[str, str]]:
    return {
        (rel, fn.name)
        for rel, functions in _modules_with_a_lookup()
        for fn in functions
        if any(scoped for _, scoped in fn.lookups)
    }


def _unscoped_lookups_with_the_org_in_scope() -> list[str]:
    exempt = _OPTIONAL_ORG_WRAPPERS
    found = []
    for rel, functions in _modules_with_a_lookup():
        for fn in functions:
            if (rel, fn.name) in exempt or not fn.names_an_org:
                continue
            found += [f"{rel}:{line} in {fn.name}" for line, scoped in sorted(fn.lookups) if not scoped]
    return found


class TestEveryCallerWithTheOrgPassesIt:
    def test_no_lookup_with_the_org_in_scope_is_left_unscoped(self) -> None:
        assert _unscoped_lookups_with_the_org_in_scope() == []

    def test_no_caller_that_scopes_its_lookup_today_stops_doing_so(self) -> None:
        """Dropping the argument can remove the function's only mention of the organisation, which hides it from the
        scan above. This pins the callers that pass it."""
        assert sorted(_SCOPED_LOOKUP_CALLERS - _scoped_lookup_callers()) == []

    @pytest.mark.parametrize(
        "source",
        [
            "async def f(p, actor):\n    return await get_caller_user(p, actor.user_id, org_id=actor.org_id)\n",
            "async def f(p, user_id, org_id):\n    return await p.get_user_by_user_id(user_id, org_id=org_id)\n",
        ],
    )
    def test_the_pin_sees_a_scoped_caller_and_notices_when_it_stops(self, tmp_path, monkeypatch, source) -> None:
        (tmp_path / "m.py").write_text(source)
        monkeypatch.setattr(f"{__name__}._APP", tmp_path)
        assert _scoped_lookup_callers() == {("m.py", "f")}
        (tmp_path / "m.py").write_text(source.replace(", org_id=actor.org_id", "").replace(", org_id=org_id", ""))
        assert _scoped_lookup_callers() == set()

    @pytest.mark.parametrize(
        "source",
        [
            "async def f(p, user_id, org_id):\n    return await p.get_user_by_user_id(user_id)\n",
            "async def f(p, user_id, org_id):\n    return await get_caller_user(p, user_id)\n",
            "async def f(self, user_id):\n    return await get_caller_user(self.p, user_id) if self.org_id else None\n",
            "async def f(p, payload):\n    x = payload['orgId']\n    return await p.get_user_by_user_id(payload['userId'])\n",
            "async def f(p, user, uid):\n    o = user.get('orgId')\n    return await p.get_user_by_user_id(uid)\n",
            "async def f(p, actor):\n    return await get_caller_user(p, actor.user_id)\n",
            "async def f(p, user_id, org_id):\n    return await p.get_user_by_user_id(user_id, org_id=None)\n",
            "async def f(p, user_id, org_id):\n    return await p.get_user_by_user_id(user_id, **{})\n",
            "async def f(p, user_id, org_id):\n    scope = {}\n    return await p.get_user_by_user_id(user_id, **scope)\n",
            "async def f(p, user_id, org_id):\n    return await p.get_user_by_user_id(user_id, **{'raise_on_error': True})\n",
            "async def f(p, user_id, org_id):\n    return await p.get_user_by_user_id(user_id, **{'org_id': None})\n",
            "async def f(p, user_id, org_id):\n    read = {'raise_on_error': True} if org_id else {}\n    return await p.get_user_by_user_id(user_id, **read)\n",
            "async def f(self):\n    return await self.data_entities_processor.get_user_by_user_id(self.uid)\n",
            "async def f(self, uid):\n    return await self.get_user_by_user_id(uid) if current_org_id() else None\n",
            "async def f(self, tx):\n    return await tx.get_user_by_user_id(self.created_by)\n",
            "async def f(self, tx):\n    return await tx.get_user_by_user_id(user_id=self.created_by)\n",
        ],
        ids=[
            "org-argument",
            "wrapper",
            "org-attribute",
            "payload-key",
            "dict-read",
            "actor-carries-org",
            "org-none",
            "empty-spread",
            "empty-spread-name",
            "non-org-spread",
            "org-none-spread",
            "non-org-spread-name",
            "entities-processor",
            "bound-org",
            "connector-creator",
            "connector-creator-keyword",
        ],
    )
    def test_the_scan_sees_an_unscoped_lookup(self, tmp_path, monkeypatch, source) -> None:
        (tmp_path / "m.py").write_text(source)
        monkeypatch.setattr(f"{__name__}._APP", tmp_path)
        assert len(_unscoped_lookups_with_the_org_in_scope()) == 1

    @pytest.mark.parametrize(
        "source",
        [
            "async def f(p, user_id, org_id):\n    return await p.get_user_by_user_id(user_id, org_id=org_id)\n",
            "async def f(p, user_id, org_id):\n    scope = {} if org_id is None else {'org_id': org_id}\n    return await get_caller_user(p, user_id, **scope)\n",
            "async def f(p, user_id, org_id):\n    return await get_caller_user(p, user_id, **user_lookup_scope(org_id))\n",
            "async def f(p, user_id, org_id):\n    read = {}\n    read.update(org_id=org_id)\n    return await p.get_user_by_user_id(user_id, **read)\n",
            "async def f(p, user_id):\n    return await p.get_user_by_user_id(user_id)\n",
        ],
        ids=["org-keyword", "optional-spread", "scope-builder", "updated-spread", "no-org-in-scope"],
    )
    def test_the_scan_accepts_a_scoped_lookup_and_one_with_no_org(self, tmp_path, monkeypatch, source) -> None:
        (tmp_path / "m.py").write_text(source)
        monkeypatch.setattr(f"{__name__}._APP", tmp_path)
        assert _unscoped_lookups_with_the_org_in_scope() == []


class TestHandlersAndStoresPassTheOrg:
    async def test_a_user_added_event_looks_the_user_up_in_its_own_org(self) -> None:
        from tests.unit.services.messaging.test_entity_handler import (
            _make_entity_service,
        )

        svc = _make_entity_service()
        svc._adopt_existing_person = AsyncMock()
        svc._get_or_create_knowledge_base = AsyncMock()
        svc._get_or_create_all_team_and_add_user = AsyncMock()
        svc._schedule_connector_link = MagicMock()
        svc.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)
        svc.graph_provider.get_user_by_email = AsyncMock(return_value=None)
        svc.graph_provider.get_document = AsyncMock(return_value={"_key": ORG_B})
        await svc._handle_user_added({"orgId": ORG_B, "userId": USER_ID, "email": "a@test.com"})
        assert svc.graph_provider.get_user_by_user_id.await_args.kwargs["org_id"] == ORG_B

    async def test_a_user_updated_event_looks_the_user_up_in_its_own_org(self) -> None:
        from tests.unit.services.messaging.test_entity_handler import (
            _make_entity_service,
        )

        svc = _make_entity_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)
        await svc._handle_user_updated({"orgId": ORG_B, "userId": USER_ID, "email": "a@test.com"})
        assert svc.graph_provider.get_user_by_user_id.await_args.kwargs["org_id"] == ORG_B

    async def test_a_user_deleted_event_looks_the_user_up_in_its_own_org(self) -> None:
        from tests.unit.services.messaging.test_entity_handler import (
            _make_entity_service,
        )

        svc = _make_entity_service()
        svc.graph_provider.get_user_by_user_id = AsyncMock(return_value=None)
        svc.graph_provider.get_user_by_email = AsyncMock(return_value=None)
        await svc._handle_user_deleted({"orgId": ORG_B, "userId": USER_ID, "email": "a@test.com"})
        assert svc.graph_provider.get_user_by_user_id.await_args.kwargs["org_id"] == ORG_B

    async def test_the_graph_transaction_store_hands_the_org_to_the_provider(self) -> None:
        from app.connectors.core.base.data_store.graph_data_store import (
            GraphTransactionStore,
        )

        store = object.__new__(GraphTransactionStore)
        store.txn = "txn-1"
        store.graph_provider = MagicMock(get_user_by_user_id=AsyncMock(return_value=None))
        await store.get_user_by_user_id(USER_ID, org_id=ORG_B)
        assert store.graph_provider.get_user_by_user_id.await_args.kwargs["org_id"] == ORG_B
        store.graph_provider.get_user_by_user_id.reset_mock()
        await store.get_user_by_user_id(USER_ID)
        assert "org_id" not in store.graph_provider.get_user_by_user_id.await_args.kwargs

    async def test_the_entities_processor_hands_the_org_to_the_store(self) -> None:
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            DataSourceEntitiesProcessor,
        )

        tx = MagicMock(get_user_by_user_id=AsyncMock(return_value=None))
        provider = MagicMock()
        provider.transaction.return_value.__aenter__ = AsyncMock(return_value=tx)
        provider.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
        processor = object.__new__(DataSourceEntitiesProcessor)
        processor.data_store_provider = provider
        await processor.get_user_by_user_id(USER_ID, org_id=ORG_B)
        assert tx.get_user_by_user_id.await_args.kwargs["org_id"] == ORG_B
        tx.get_user_by_user_id.reset_mock()
        await processor.get_user_by_user_id(USER_ID)
        assert "org_id" not in tx.get_user_by_user_id.await_args.kwargs


ORG_A = "org-a"


class _UsersByOrg:
    """A user store holding ``USER_ID`` in ``ORG_B`` only. A lookup with ``org_id`` reads that org alone."""

    def __init__(self, *orgs: str) -> None:
        self.orgs = orgs or (ORG_B,)
        self.asked: list[str | None] = []
        self.transactions: list[str | None] = []

    def doc(self, org: str) -> dict:
        return {"_key": f"key-{org}", "userId": USER_ID, "orgId": org, "email": f"{org}@test.com"}

    async def __call__(
        self, user_id: str = "", *, raise_on_error: bool = False, org_id: str | None = None, transaction: str | None = None
    ) -> dict | None:
        self.asked.append(org_id)
        self.transactions.append(transaction)
        if user_id != USER_ID:
            return None
        org = self.orgs[0] if org_id is None else org_id
        return self.doc(org) if org in self.orgs else None


class _Processor:
    """An entities processor of ``org_id`` whose user lookup reads ``_UsersByOrg``."""

    def __init__(self, org_id: str, users: _UsersByOrg) -> None:
        from app.models.entities import User

        self.org_id = org_id
        self.users = users
        self._user = User
        self.on_new_app_users = AsyncMock()

    async def get_user_by_user_id(self, user_id: str, *, raise_on_error: bool = False, org_id: str | None = None) -> dict | None:
        raw = await self.users(user_id, raise_on_error=raise_on_error, org_id=org_id)
        return self._user.from_arango_user(raw) if raw else None


def _connector(cls: type, org_id: str, users: _UsersByOrg) -> object:
    connector = object.__new__(cls)
    connector.created_by = USER_ID
    connector.scope = "PERSONAL"
    connector.connector_id = "conn-1"
    connector.logger = MagicMock()
    connector.data_entities_processor = _Processor(org_id, users)
    connector.data_source = None
    connector._creator = None
    connector.get_app_users = lambda users: users
    return connector


def _smb() -> object:
    from app.connectors.sources.smb.connector import SmbConnector

    return SmbConnector


def _cifs() -> object:
    from app.connectors.sources.cifs.connector import CifsConnector

    return CifsConnector


def _demo() -> object:
    from app.connectors.sources.demo.connector import DemoConnector

    return DemoConnector


def _s3() -> object:
    from app.connectors.sources.s3.connector import S3Connector

    return S3Connector


def _github_teams() -> object:
    from app.connectors.sources.github_teams.connector import GitHubTeamsConnector

    return GitHubTeamsConnector


async def _creator_of(cls_of, method: str, org_id: str, users: _UsersByOrg) -> str | None:
    """Run ``method`` and answer the email of the creator it resolved, or None."""
    connector = _connector(cls_of(), org_id, users)
    try:
        result = await getattr(connector, method)()
    except LookupError:  # ``_load_creator`` raises when the creator is not found
        return None
    if method == "_resolve_creator_identity":
        return getattr(connector, "creator_email", None)
    if method == "_ensure_scope_edges":
        added = connector.data_entities_processor.on_new_app_users.await_args
        return added.args[0][0].email if added else None
    return getattr(result, "email", None)


_CONNECTOR_CREATOR_LOOKUPS = [
    (_smb, "_ensure_scope_edges"),
    (_cifs, "_ensure_scope_edges"),
    (_demo, "_installer_app_user"),
    (_s3, "_load_creator"),
    (_github_teams, "_resolve_creator_identity"),
]


class TestConnectorsReadTheirCreatorInTheirOwnOrg:
    @pytest.mark.parametrize(("cls_of", "method"), _CONNECTOR_CREATOR_LOOKUPS)
    async def test_the_creator_of_the_connectors_org_is_found(self, cls_of, method) -> None:
        users = _UsersByOrg(ORG_B)
        assert await _creator_of(cls_of, method, ORG_B, users) == f"{ORG_B}@test.com"
        assert users.asked == [ORG_B]

    @pytest.mark.parametrize(("cls_of", "method"), _CONNECTOR_CREATOR_LOOKUPS)
    async def test_a_user_of_another_org_is_not_the_creator(self, cls_of, method) -> None:
        users = _UsersByOrg(ORG_B)
        assert await _creator_of(cls_of, method, ORG_A, users) is None
        assert users.asked == [ORG_A]

    @pytest.mark.parametrize(("org_id", "email"), [(ORG_B, f"{ORG_B}@test.com"), (ORG_A, None)])
    async def test_the_cached_creator_email_is_read_in_the_connectors_org(self, org_id, email) -> None:
        users = _UsersByOrg(ORG_B)
        from app.connectors.core.registry.connector_builder import ConnectorScope

        connector = _connector(_smb(), org_id, users)
        connector.scope = ConnectorScope.PERSONAL.value
        connector.creator_email = None
        tx = MagicMock(get_user_by_user_id=users)
        connector.data_store_provider = MagicMock()
        connector.data_store_provider.transaction.return_value.__aenter__ = AsyncMock(return_value=tx)
        connector.data_store_provider.transaction.return_value.__aexit__ = AsyncMock(return_value=False)
        await connector._load_creator_email(raise_on_error=True)
        assert connector.creator_email == email
        assert users.asked == [org_id]

    @pytest.mark.parametrize(("org_id", "found"), [(ORG_B, True), (ORG_A, False)])
    async def test_an_explicit_impersonation_user_is_read_in_the_processors_org(self, org_id, found) -> None:
        from fastapi import HTTPException

        from app.connectors.sources.google.common.impersonation import (
            resolve_explicit_user,
        )

        processor = _Processor(org_id, _UsersByOrg(ORG_B))
        if found:
            assert (await resolve_explicit_user(MagicMock(), processor, USER_ID)).org_id == ORG_B
        else:
            with pytest.raises(HTTPException):
                await resolve_explicit_user(MagicMock(), processor, USER_ID)

    @pytest.mark.parametrize(("org_id", "key"), [(ORG_B, f"key-{ORG_B}"), (ORG_A, None)])
    async def test_the_connector_authenticator_is_read_in_the_processors_org(self, org_id, key) -> None:
        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            DataSourceEntitiesProcessor,
        )

        tx = MagicMock(
            get_app_by_id=AsyncMock(return_value=MagicMock(authenticated_by=USER_ID)),
            get_user_by_user_id=_UsersByOrg(ORG_B),
        )
        authenticated_by, user = await DataSourceEntitiesProcessor._authenticator(tx, "conn-1", None, org_id=org_id)
        assert authenticated_by == USER_ID
        assert user.get("_key") == key


    @pytest.mark.parametrize(("org_id", "key"), [(ORG_B, f"key-{ORG_B}"), (ORG_A, None)])
    async def test_the_linked_source_account_is_read_through_the_authenticator_in_the_processors_org(self, org_id, key) -> None:
        from contextlib import asynccontextmanager

        from app.connectors.core.base.data_processor.data_source_entities_processor import (
            DataSourceEntitiesProcessor,
        )

        users = _UsersByOrg(ORG_B)
        tx = MagicMock(
            get_app_by_id=AsyncMock(return_value=MagicMock(authenticated_by=USER_ID)),
            get_user_by_user_id=users,
            get_edges_from_node=AsyncMock(return_value=[{"connectorId": "conn-1", "_to": "users/acct-1"}]),
            get_edge=AsyncMock(return_value={"sourceUserId": "src-1"}),
        )

        @asynccontextmanager
        async def transaction() -> AsyncIterator[MagicMock]:
            yield tx

        processor = DataSourceEntitiesProcessor.__new__(DataSourceEntitiesProcessor)
        processor.org_id = org_id
        processor.data_store_provider = MagicMock(transaction=transaction)
        linked = await processor.get_linked_source_user_id("conn-1", None)
        assert users.asked == [org_id]  # never an unscoped read, which could return another org's user
        if key:
            assert linked == "src-1"
            tx.get_edges_from_node.assert_awaited_once()
            assert tx.get_edges_from_node.await_args.args[0] == f"users/{key}"
        else:
            assert linked is None
            tx.get_edges_from_node.assert_not_awaited()


def _provider(store: str) -> object:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from app.services.graph_db.postgres.provider import PostgresGraphProvider

    cls = {"arango": ArangoHTTPProvider, "neo4j": Neo4jProvider, "postgres": PostgresGraphProvider}[store]
    provider = cls.__new__(cls)
    provider.logger = MagicMock()
    return provider


def _bound(org_id: str) -> object:
    from app.core import org_context as oc

    return oc.bind(oc.OrgContext(org_id, "user-1", "user", "jwt", "req-1"))


class TestStoresReadTheUserInTheOrgTheyServe:
    @pytest.mark.parametrize("store", ["arango", "neo4j", "postgres"])
    @pytest.mark.parametrize(("app_org", "found"), [(ORG_B, True), (ORG_A, False)])
    async def test_an_apps_creator_is_read_in_the_apps_org(self, store, app_org, found) -> None:
        provider = _provider(store)
        provider.get_document = AsyncMock(return_value={"_key": "conn-1", "createdBy": USER_ID, "orgId": app_org})
        provider.get_user_by_user_id = users = _UsersByOrg(ORG_B)
        with _bound(app_org):
            creator = await provider.get_app_creator_user("conn-1")
        assert (creator is not None) is found
        assert users.asked == [app_org]

    @pytest.mark.parametrize("store", ["arango", "neo4j"])
    @pytest.mark.parametrize("stored", ["", None])
    @pytest.mark.parametrize(("linked", "asked"), [(ORG_B, [ORG_B]), (ORG_A, [ORG_A]), (None, [])])
    async def test_an_unstamped_apps_creator_is_read_in_its_linked_org(self, store, stored, linked, asked) -> None:
        """An app the orgId backfill has not reached is of the one organisation linked to it; with none (no link, or
        several) its creator is not read at all."""
        provider = _provider(store)
        provider.get_document = AsyncMock(return_value={"_key": "conn-1", "createdBy": USER_ID, "orgId": stored})
        if store == "arango":
            provider.http_client = MagicMock(execute_aql=AsyncMock(return_value=[linked]))
            read = provider.http_client.execute_aql
        else:
            provider.client = MagicMock(execute_query=AsyncMock(return_value=[{"org": linked}]))
            read = provider.client.execute_query
        provider.get_user_by_user_id = users = _UsersByOrg(ORG_B)
        creator = await provider.get_app_creator_user("conn-1")
        assert (creator is not None) is (linked == ORG_B)
        assert users.asked == asked
        assert ("orgAppRelation" if store == "arango" else "ORG_APP_RELATION") in read.await_args.args[0]

    async def test_an_unstamped_apps_creator_is_read_in_the_bound_org_on_postgres(self) -> None:
        provider = _provider("postgres")
        provider.get_document = AsyncMock(return_value={"_key": "conn-1", "createdBy": USER_ID, "orgId": ""})
        provider.get_user_by_user_id = users = _UsersByOrg(ORG_B)
        with _bound(ORG_B):
            creator = await provider.get_app_creator_user("conn-1")
        assert creator is not None
        assert users.asked == [None]   # the bound org (``_mine``), never the empty one

    async def test_an_apps_creator_is_read_on_the_callers_transaction_on_postgres(self) -> None:
        provider = _provider("postgres")
        provider.get_document = AsyncMock(return_value={"_key": "conn-1", "createdBy": USER_ID, "orgId": ORG_B})
        provider.get_user_by_user_id = users = _UsersByOrg(ORG_B)
        with _bound(ORG_B):
            creator = await provider.get_app_creator_user("conn-1", transaction="txn-1")
        assert creator is not None
        assert users.transactions == ["txn-1"]

    def test_the_user_store_fake_takes_what_the_real_lookup_takes(self) -> None:
        # @_soft answers a TypeError from a fake that lags the real signature as "no user", so the tests above would pass or fail on it.
        real = inspect.signature(_provider("postgres").get_user_by_user_id).parameters
        assert list(inspect.signature(_UsersByOrg()).parameters) == list(real)

    @pytest.mark.parametrize(("bound_org", "unknown_user"), [(ORG_B, False), (ORG_A, True)])
    async def test_a_knowledge_base_writer_is_read_in_the_bound_org(self, bound_org, unknown_user) -> None:
        provider = _provider("postgres")
        provider.get_user_by_user_id = users = _UsersByOrg(ORG_B)
        provider.kb_exists = AsyncMock(return_value=False)
        with _bound(bound_org):
            answer = await provider._kb_writer("kb-1", USER_ID)
        assert users.asked == [bound_org]
        assert (answer["reason"] == f"User not found: {USER_ID}") is unknown_user

    @pytest.mark.parametrize(("bound_org", "refused_as_unknown"), [(ORG_B, False), (ORG_A, True)])
    async def test_a_record_deleter_is_read_in_the_bound_org(self, bound_org, refused_as_unknown) -> None:
        provider = _provider("postgres")
        provider.get_user_by_user_id = users = _UsersByOrg(ORG_B)
        provider._drows = AsyncMock(return_value=[])
        with _bound(bound_org):
            refusal = await provider._refuse_without_delete_role("rec-1", {}, USER_ID, None)
        assert users.asked == [bound_org]
        assert (refusal == {"success": False, "code": 404, "reason": f"User not found: {USER_ID}"}) is refused_as_unknown
