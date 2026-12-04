"""A user lookup made for a known organisation is bound to it.

A caller that knows the organisation it acts for passes it (``org_id=``, or the ``**user_lookup_scope(org_id)``
spread), so it reads that organisation's user. Covered here:

* a source scan of ``app/``: every ``get_user_by_user_id`` / ``get_caller_user`` call made in a function that has an
  organisation in scope passes it, and the callers that pass it today keep doing so;
* the handlers and stores that forward the organisation do so, and leave a call without one as it was.
"""

from __future__ import annotations

import ast
import functools
from pathlib import Path
from typing import NamedTuple
from unittest.mock import AsyncMock, MagicMock

import pytest

USER_ID = "ext-user-1"
ORG_B = "org-b"

_APP = Path(__file__).resolve().parents[4] / "app"
_LOOKUPS = {"get_user_by_user_id", "get_caller_user"}
_ORG_NAMES = {"org_id", "orgId", "organization_id"}
# An ``Actor`` carries the organisation as ``actor.org_id``.
_ORG_CARRIERS = {"actor"}

# Takes ``org_id`` as an optional argument and branches on it: the call without one keeps its old shape, the other passes it
# (``_SCOPED_LOOKUP_CALLERS`` pins that it still does).
_OPTIONAL_ORG_WRAPPERS = {("utils/user_lookup.py", "get_user_or_503")}

# Every caller below passes the organisation today. The set may grow, never shrink: a caller that stops scoping its
# lookup fails here even when the organisation is no longer named anywhere else in the function.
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
        ('connectors/core/base/data_processor/data_source_entities_processor.py', 'get_connector_creator'),
        ('connectors/core/base/data_processor/data_source_entities_processor.py', 'get_user_by_user_id'),
        ('connectors/core/base/data_store/graph_data_store.py', 'get_user_by_user_id'),
        ('connectors/sources/atlassian/confluence_datacenter_personal/connector.py', 'run_sync'),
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
        ('services/graph_db/neo4j/neo4j_provider.py', 'reindex_record_group_records'),
        ('services/graph_db/neo4j/neo4j_provider.py', 'reindex_single_record'),
        ('services/graph_db/neo4j/neo4j_provider.py', 'update_agent_permission'),
        ('services/graph_db/postgres/delete.py', 'delete_record'),
        ('services/graph_db/postgres/entity_access.py', 'get_entity_access_context'),
        ('services/graph_db/postgres/permissions.py', 'check_record_access_with_details'),
        ('services/graph_db/postgres/permissions.py', 'get_accessible_connector_types'),
        ('services/graph_db/postgres/permissions.py', 'get_accessible_containers'),
        ('services/graph_db/postgres/permissions.py', 'get_accessible_virtual_record_ids'),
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
    """A local, argument or attribute (``org_id``, ``self.org_id``, ``actor.org_id``), or a payload key
    (``payload["orgId"]``, ``user.get("orgId")``) that carries an organisation."""
    if isinstance(node, ast.arg | ast.Attribute | ast.Name):
        name = getattr(node, "arg", None) or getattr(node, "attr", None) or getattr(node, "id", None)
        return name in _ORG_NAMES | _ORG_CARRIERS
    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value in _ORG_NAMES
    if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "get" and node.args:
        return isinstance(node.args[0], ast.Constant) and node.args[0].value in _ORG_NAMES
    return False


def _is_empty_dict(fn: ast.AST, value: ast.expr) -> bool:
    """``{}``, or a name every assignment to which, in the function, is ``{}``."""
    if isinstance(value, ast.Dict):
        return not value.keys
    if isinstance(value, ast.Name):
        assigned = [
            n.value
            for n in ast.walk(fn)
            if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == value.id for t in n.targets)
        ]
        return bool(assigned) and all(isinstance(v, ast.Dict) and not v.keys for v in assigned)
    return False


def _scopes_the_lookup(fn: ast.AST, call: ast.Call) -> bool:
    for keyword in call.keywords:
        if keyword.arg == "org_id":
            # ``org_id=None`` is the unscoped lookup, spelled out.
            if not (isinstance(keyword.value, ast.Constant) and keyword.value.value is None):
                return True
        elif keyword.arg is None and not _is_empty_dict(fn, keyword.value):
            return True  # ``**scope``: the optional spread of a caller that keeps its old call shape
    return False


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
            "async def f(p, user_id):\n    return await p.get_user_by_user_id(user_id)\n",
        ],
        ids=["org-keyword", "optional-spread", "no-org-in-scope"],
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
