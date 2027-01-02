"""The PostgreSQL graph provider (``DATA_STORE=postgres``): it is opt-in, it comes from the factory over the shared database runtime, and it keeps up with the graph interface."""
from __future__ import annotations

import ast
import inspect
import json
import logging
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.services.graph_db.graph_db_provider_factory import GraphDBProviderFactory
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.postgres import core
from app.services.graph_db.postgres.base import NotImplementedInPostgres, PgBase
from app.services.graph_db.postgres.codegraph import CodeGraphMixin
from app.services.graph_db.postgres.delete import DeleteMixin
from app.services.graph_db.postgres.hierarchy import HierarchyMixin, HubMixin
from app.services.graph_db.postgres.identity import IdentityMixin
from app.services.graph_db.postgres.kb import KbMixin
from app.services.graph_db.postgres.kb_listings import KbListingsMixin
from app.services.graph_db.postgres.legacy_migrations import LegacyMigrationMixin
from app.services.graph_db.postgres.lookups import LookupsMixin
from app.services.graph_db.postgres.organizations import OrganizationsMixin
from app.services.graph_db.postgres.people import PeopleMixin
from app.services.graph_db.postgres.permissions import PermissionsMixin
from app.services.graph_db.postgres.provider import PostgresGraphProvider, unimplemented
from app.services.graph_db.postgres.record_query import RecordQueryMixin
from app.services.graph_db.postgres.records import RecordsMixin
from app.services.graph_db.postgres.sync_state import SyncStateMixin
from app.services.graph_db.postgres.taxonomy import TaxonomyMixin
from app.services.graph_db.postgres.trash import TrashMixin

FACTORY = "app.services.graph_db.graph_db_provider_factory.GraphDBProviderFactory"


# ---- the factory: off unless asked for --------------------------------------------------------------------------------------------------

@pytest.mark.asyncio
@pytest.mark.parametrize("env", [{}, {"DATA_STORE": "arangodb"}, {"DATA_STORE": "neo4j"}])
async def test_without_data_store_postgres_nothing_postgres_is_built(env: dict) -> None:
    """The default (and the other stores) never reach the PostgreSQL branch: no pool is acquired and no provider is made."""
    with patch.dict(os.environ, env, clear=False), patch("app.core.db.shared.acquire_db", new_callable=AsyncMock) as acquire, \
            patch(f"{FACTORY}._create_arango_http_provider", new_callable=AsyncMock), patch(f"{FACTORY}._create_neo4j_provider", new_callable=AsyncMock), \
            patch("app.services.graph_db.postgres.provider.PostgresGraphProvider") as pg:
        if not env:
            os.environ.pop("DATA_STORE", None)
        await GraphDBProviderFactory.create_provider(MagicMock(), MagicMock())
    acquire.assert_not_awaited()
    pg.assert_not_called()


@pytest.mark.asyncio
async def test_data_store_postgres_builds_the_provider_over_the_shared_runtime() -> None:
    """The provider gets its pool from ``acquire_db`` (one per process and loop), with the config of the process's own service role, never a client of its own."""
    db, config = MagicMock(), MagicMock()
    with patch.dict(os.environ, {"DATA_STORE": "Postgres", "PG_RUNTIME_SERVICE": "indexing"}), \
            patch("app.core.db.shared.acquire_db", new_callable=AsyncMock, return_value=db) as acquire, \
            patch("app.core.db.DbConfig.from_env", return_value="cfg") as from_env:
        provider = await GraphDBProviderFactory.create_provider(logging.getLogger("t"), config)
    from_env.assert_called_once_with("indexing")
    acquire.assert_awaited_once_with("cfg")
    assert isinstance(provider, PostgresGraphProvider)
    assert provider._db is db and provider.config_service is config


@pytest.mark.asyncio
async def test_an_unknown_store_still_names_postgres_among_the_choices() -> None:
    with patch.dict(os.environ, {"DATA_STORE": "cassandra"}), pytest.raises(ValueError, match="'postgres'"):
        await GraphDBProviderFactory.create_provider(MagicMock(), MagicMock())


# ---- parity with the interface ----------------------------------------------------------------------------------------------------------

def test_every_interface_method_is_implemented_or_stubbed_and_a_stub_says_so() -> None:
    abstract = set(IGraphDBProvider.__abstractmethods__)
    assert not PostgresGraphProvider.__abstractmethods__          # it can be built
    assert set(unimplemented()) <= abstract
    assert {"get_document", "batch_upsert_nodes", "create_node_if_absent", "get_existing_keys", "batch_create_edges"}.isdisjoint(unimplemented())
    assert "execute_query" in unimplemented()                      # a raw query has no meaning on this store
    # read by the skills API and the control plane's membership port, which answer 503 when it raises
    assert "get_user_team_roles" not in unimplemented()


@pytest.mark.asyncio
async def test_a_stubbed_method_raises_not_implemented_instead_of_returning_nothing() -> None:
    p = PostgresGraphProvider(logging.getLogger("t"), MagicMock())
    with pytest.raises(NotImplementedInPostgres, match="execute_query"):
        await p.execute_query("RETURN 1")


# The record query, its role-carrier note and the commenter backfill stamps it reads: the knowledge-graph policy offers find_records only where a store serves all of them.
RECORD_QUERY_METHODS = ("get_record_query_candidates", "get_record_query_rows", "count_record_query_rows", "get_role_carriers", "backfill_role_carriers", "get_commenter_backfill_stamps",
                        "backfill_chat_authors", "get_chat_author_stamps")


def test_the_record_query_is_served_as_a_whole() -> None:
    p = PostgresGraphProvider(logging.getLogger("t"), MagicMock())
    assert set(RECORD_QUERY_METHODS).isdisjoint(unimplemented())
    assert all(p.serves(name) for name in RECORD_QUERY_METHODS)
    assert p.serves("get_person_nodes") and p.serves("find_people") and not p.serves("execute_query")


@pytest.mark.asyncio
async def test_a_record_query_call_with_no_org_bound_raises_and_one_for_another_org_too() -> None:
    from app.core.org_context import MissingOrgContext, OrgContext, OrgMismatch, bind
    from app.modules.retrieval.entity_permissions import AdmittedIds
    from app.modules.retrieval.record_query.folded import RowFields

    p = PostgresGraphProvider(logging.getLogger("t"), MagicMock())
    calls = {
        # Each asks for nothing: the answer would be empty, and a missing org must not look like that.
        "get_record_query_candidates": lambda org: p.get_record_query_candidates(org, connector_ids=[], pushdown={}),
        "get_record_query_rows": lambda org: p.get_record_query_rows(org, admitted=AdmittedIds.for_system_job(org, []), pushdown={}),
        "count_record_query_rows": lambda org: p.count_record_query_rows(org, admitted=AdmittedIds.for_system_job(org, []), pushdown={}, fields=RowFields(())),
        "get_role_carriers": lambda org: p.get_role_carriers(org, []),
        "backfill_role_carriers": lambda org: p.backfill_role_carriers(org, "app-1"),
        "get_commenter_backfill_stamps": lambda org: p.get_commenter_backfill_stamps(org, []),
        "backfill_chat_authors": lambda org: p.backfill_chat_authors(org, "app-1"),
        "get_chat_author_stamps": lambda org: p.get_chat_author_stamps(org, []),
    }
    assert set(calls) == set(RECORD_QUERY_METHODS)
    for name, call in calls.items():
        with pytest.raises(MissingOrgContext):
            await call("org-1")
        with bind(OrgContext("org-1", None, "job", "job:t", "t")), pytest.raises(OrgMismatch):
            await call("org-2")
        assert not p._db.run.called, name


def test_every_other_store_serves_every_method_by_default() -> None:
    assert IGraphDBProvider.serves(MagicMock(spec=IGraphDBProvider), "get_record_query_candidates") is True


@pytest.mark.parametrize("name", sorted(unimplemented()))
def test_a_stub_keeps_the_signature_of_the_interface_method(name: str) -> None:
    """Callers and the cross-provider tests read the parameters (``raise_on_error``, ``transaction``) off the class."""
    stub = getattr(PostgresGraphProvider, name)
    assert inspect.signature(stub) == inspect.signature(getattr(IGraphDBProvider, name))
    assert not getattr(stub, "__isabstractmethod__", False)


def _mismatches(name: str) -> list[str]:
    want = inspect.signature(inspect.unwrap(getattr(IGraphDBProvider, name))).parameters
    have = inspect.signature(inspect.unwrap(getattr(PostgresGraphProvider, name))).parameters
    out = []
    for pname, p in want.items():
        q = have.get(pname)
        if q is None:
            out.append(f"{pname}: missing")
        elif q.kind is not p.kind:
            out.append(f"{pname}: {q.kind.name}, the interface says {p.kind.name}")
        elif q.default is inspect.Parameter.empty and p.default is not inspect.Parameter.empty:
            out.append(f"{pname}: required here, optional in the interface")
    out += [f"{pname}: required here, optional in the interface" for pname, q in have.items()
            if pname not in want and q.default is inspect.Parameter.empty and q.kind not in (q.VAR_POSITIONAL, q.VAR_KEYWORD) and pname != "self"]
    shared = [n for n in want if n in have and want[n].kind in (want[n].POSITIONAL_ONLY, want[n].POSITIONAL_OR_KEYWORD)]
    if [n for n in have if n in shared] != shared:
        out.append("positional order differs")
    return out


IMPLEMENTED = sorted(n for n, _ in inspect.getmembers(IGraphDBProvider, inspect.isfunction)
                     if not n.startswith("_") and n not in unimplemented() and n in {*vars(core.CoreMixin), *vars(PermissionsMixin), *vars(IdentityMixin), *vars(CodeGraphMixin), *vars(RecordsMixin), *vars(HierarchyMixin), *vars(HubMixin), *vars(TrashMixin), *vars(LookupsMixin), *vars(DeleteMixin), *vars(KbMixin), *vars(KbListingsMixin), *vars(SyncStateMixin), *vars(TaxonomyMixin), *vars(LegacyMigrationMixin),
                                                       *vars(PeopleMixin), *vars(OrganizationsMixin), *vars(RecordQueryMixin)})


@pytest.mark.parametrize("name", IMPLEMENTED)
def test_an_implemented_method_accepts_what_the_interface_declares(name: str) -> None:
    assert inspect.iscoroutinefunction(getattr(PostgresGraphProvider, name)) == inspect.iscoroutinefunction(getattr(IGraphDBProvider, name))
    assert not _mismatches(name)


def test_the_foundation_implements_the_generic_documents_and_edges() -> None:
    assert len(IMPLEMENTED) >= 20


# ---- structure --------------------------------------------------------------------------------------------------------------------------

def test_no_name_is_defined_by_a_mixin_and_the_base_class() -> None:
    """A name defined twice is silently decided by the MRO."""
    names = {m: {n for n in vars(m) if not (n.startswith("__") and n.endswith("__"))} for m in (core.CoreMixin, PermissionsMixin, IdentityMixin, CodeGraphMixin, RecordsMixin, HierarchyMixin, HubMixin, TrashMixin, LookupsMixin, DeleteMixin, KbMixin, KbListingsMixin, SyncStateMixin, TaxonomyMixin, LegacyMigrationMixin,
                                                                                                 PeopleMixin, OrganizationsMixin, RecordQueryMixin)}
    mixins = list(names)
    assert not [n for i, a in enumerate(mixins) for b in mixins[i + 1:] for n in names[a] & names[b]], "defined by two mixins"
    assert not [n for ns in names.values() for n in ns if n in vars(PgBase)]


def test_the_provider_keeps_the_config_service_callers_read_from_it() -> None:
    config = MagicMock()
    assert PostgresGraphProvider(logging.getLogger("t"), MagicMock(), config_service=config).config_service is config
    assert PostgresGraphProvider(logging.getLogger("t"), MagicMock()).config_service is None


# ---- the methods the interface gained so that callers need not know the concrete provider ----------------------------------------------------

HELPERS = ["_normalize_name", "_normalized_name_variants_lower", "_generate_upload_message", "_analyze_upload_structure", "_populate_file_destinations"]
CALLER_METHODS = ["_get_kb_context_for_record", "_fetch_existing_file_names_in_parent", "_validate_upload_context",
                  "_create_reindex_event_payload", "delete_inherit_permissions_relation_record_group", "get_user_apps",
                  "delete_all_edges_for_node", "get_template", "clone_agent_template", "get_all_agent_templates", "update_agent_template",
                  "delete_agent_template", "get_all_agents", "update_agent", "delete_agent"]


def _providers() -> list[type]:
    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    return [ArangoHTTPProvider, Neo4jProvider, PostgresGraphProvider]


@pytest.mark.parametrize("provider", _providers(), ids=lambda c: c.__name__)
def test_every_provider_has_every_method_callers_use(provider: type) -> None:
    assert not provider.__abstractmethods__
    for name in CALLER_METHODS:
        assert name in IGraphDBProvider.__abstractmethods__
        assert callable(getattr(provider, name))


def _raises_only(fn: ast.AST) -> bool:
    body = fn.body[1:] if ast.get_docstring(fn) is not None else fn.body
    exc = body[0].exc if len(body) == 1 and isinstance(body[0], ast.Raise) else None
    exc = exc.func if isinstance(exc, ast.Call) else exc
    return isinstance(exc, ast.Name) and exc.id == "NotImplementedError"


def raising_defaults() -> set[str]:
    """Interface methods that are not abstract but whose default only raises NotImplementedError: a store that does not override one raises
    wherever it is called, and nothing flags it at construction (unlike an abstract method, which ``unimplemented()`` stubs and lists)."""
    tree = ast.parse(inspect.getsource(inspect.getmodule(IGraphDBProvider)))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == IGraphDBProvider.__name__)
    return {f.name for f in cls.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and f.name not in IGraphDBProvider.__abstractmethods__ and _raises_only(f)}


# Raising defaults PostgreSQL may leave unimplemented, each with the reason it is safe to.
RAISING_DEFAULTS_NOT_ON_POSTGRES = {
    # data repairs of the other stores; their app/migrations/*_migration.py callers catch NotImplementedError and skip
    "backfill_app_org_ids", "split_link_edges", "backfill_hierarchy", "drop_redundant_group_edges", "normalize_folder_mime_types", "stamp_kh_listing_state",
    "stamp_kh_children_order",
    # a node delete cascades to its edges on PostgreSQL, so no team edge can outlive its team
    "remove_dangling_team_edges",
    # only the Neo4j and ArangoDB browse paths call these (_with_readable_children and _kh_v3_scoped_start_access); PostgreSQL browses in kh_browse.py
    "_kh_v3_child_ids", "_kh_v3_declared_scope", "_kh_v3_start_lineage",
    # ACL_FILTER_MODE shadow/scopes fails a search at start. shortcut: the scope filter is not served on PostgreSQL, implement the view (and
    # `permission_stamp_graph`, which it refuses with NotImplementedInPostgres) before it is
    "permission_hierarchy_view",
}


def test_every_raising_default_of_the_interface_is_overridden_by_the_postgres_provider_or_allowed_with_a_reason() -> None:
    raising = raising_defaults()
    mro = PostgresGraphProvider.__mro__
    missing = {n for n in raising if not any(n in vars(c) for c in mro[:mro.index(IGraphDBProvider)])}
    assert {"remove_user_access_to_connector", "get_virtual_record_holders", "set_record_properties"} <= raising      # the scan still finds them
    assert sorted(missing - RAISING_DEFAULTS_NOT_ON_POSTGRES) == [], "the interface's default raises: implement it on PostgreSQL"
    assert sorted(RAISING_DEFAULTS_NOT_ON_POSTGRES - missing) == [], "allowed but implemented (or no longer a raising default): drop it from the list"


@pytest.mark.parametrize("name", CALLER_METHODS)
def test_a_caller_method_of_the_postgres_provider_is_implemented_or_stubbed_never_empty(name: str) -> None:
    if name in unimplemented():
        return
    assert inspect.iscoroutinefunction(getattr(PostgresGraphProvider, name))


def test_the_shared_name_and_upload_helpers_give_what_each_store_gave() -> None:
    """The interface now holds the helpers the Arango and Neo4j providers each carried; the answers are the same on all three."""
    files = [{"filePath": "a/b/x.txt"}, {"filePath": "a/y.txt"}, {"filePath": "z.txt"}]
    valid = {"upload_target": "folder", "parent_folder": {"id": "p1"}}
    result = {"total_created": 3, "folders_created": 2, "failed_files": ["f"], "skipped_files": []}
    out = []
    for cls in _providers():
        p = object.__new__(cls)
        out.append((p._normalize_name("  e\u0301cole "), p._normalize_name(None), p._normalized_name_variants_lower(" Ée "),
                    p._generate_upload_message(result, "folder"), p._analyze_upload_structure(files, valid)))
    assert out[0] == out[1] == out[2]
    assert out[2][0] == "\u00e9cole" and out[2][1] is None


@pytest.mark.asyncio
async def test_ping_runs_one_constant_select_through_the_service_role() -> None:
    """The health probe costs one `SELECT 1` and reads no org or graph rows."""
    tx = MagicMock(fetchval=AsyncMock(return_value=1))
    db = MagicMock()
    db.runtime_uow.return_value.__aenter__ = AsyncMock(return_value=tx)
    db.runtime_uow.return_value.__aexit__ = AsyncMock(return_value=False)
    await PgBase(logging.getLogger("t"), db).ping()
    tx.fetchval.assert_awaited_once_with("/* pipeshub:graph.ping */ SELECT 1")


@pytest.mark.asyncio
@pytest.mark.parametrize(("org_id", "found"), [("o1", True), ("o2", False)])
async def test_get_user_by_email_reads_only_the_ambient_org(org_id: str | None, found: bool) -> None:
    """An ``org_id`` is checked against the bound org, never put into the query: a different org reads as no user. (None is refused:
    test_an_org_argument_of_none_is_refused_even_inside_an_org.)"""
    from app.core.org_context import for_org
    from app.services.graph_db.postgres import identity

    p = object.__new__(IdentityMixin)
    p.logger = logging.getLogger("t")
    p._principals_by_email = AsyncMock(return_value=[{"doc": {"email": "a@x.io", "orgId": "o1"}}])      # the vetted read, which takes the ambient org itself
    user = object()
    with for_org("o1", job="t"), patch.object(identity, "_arango", lambda d, _c: d), \
            patch.object(identity.User, "from_arango_user", return_value=user):
        got = await p.get_user_by_email("A@x.io", org_id=org_id)
    assert got is (user if found else None)
    if found:
        assert p._principals_by_email.await_args.args[:2] == (["users"], ["A@x.io"])
    else:
        p._principals_by_email.assert_not_awaited()


class TestReplaceRecordEntityRelations:
    """The record is locked, then one org-scoped statement: the new edges are written and only that origin's other edges of the record go."""

    @staticmethod
    async def _run(edges: list[dict], collections: list[str] | None = None, origin: str = "EXTRACTED") -> tuple[str, tuple]:
        from app.core.org_context import OrgContext, bind

        provider = PostgresGraphProvider.__new__(PostgresGraphProvider)
        provider.logger = logging.getLogger("t")
        seen: dict = {}

        async def q(fn, transaction, write=False):  # noqa: ANN202
            tx = MagicMock()
            tx.fetch = AsyncMock(side_effect=lambda sql, *args: seen.update(lock=(sql, args), locked_first="sql" not in seen))
            tx.execute = AsyncMock(side_effect=lambda sql, *args: seen.update(sql=sql, args=args))
            await fn(tx)
            seen["write"] = write

        provider._q = q
        with bind(OrgContext("org-1", None, "job", "job:test", "t")):
            await provider.replace_record_entity_relations("r1", collections or ["organizations"], origin, edges)
        assert seen["write"] is True
        lock, args = seen["lock"]
        assert seen["locked_first"] and "org_id = $1" in lock and "FOR NO KEY UPDATE" in lock and args == ("org-1", ["r1"])
        return seen["sql"], seen["args"]

    @pytest.mark.asyncio
    async def test_it_is_one_statement_scoped_by_org_record_origin_and_collections(self) -> None:
        edge = {"_from": "records/r1", "_to": "organizations/o1", "edgeType": "MENTIONS", "origin": "EXTRACTED", "createdAtTimestamp": 1}
        sql, args = await self._run([edge], ["organizations", "users"])
        assert sql.count("INSERT INTO") == 1 and sql.count("DELETE FROM") == 1
        assert "d.org_id = $1" in sql and "d.from_id = ANY($3::text[])" in sql and "d.to_coll = ANY($4::text[])" in sql
        assert "coalesce(d.doc->>'origin', $5) = $6" in sql and "NOT EXISTS (SELECT 1 FROM ins" in sql
        assert (args[0], args[2], args[3], args[4], args[5]) == ("org-1", ["r1"], ["organizations", "users"], "INFERRED", "EXTRACTED")

    @pytest.mark.asyncio
    async def test_the_records_of_a_batch_are_replaced_in_one_statement_with_each_edge_once(self) -> None:
        from app.core.org_context import OrgContext, bind

        provider = PostgresGraphProvider.__new__(PostgresGraphProvider)
        provider.logger = logging.getLogger("t")
        calls: list = []
        locks: list = []
        roles: list = []

        async def q(fn, transaction, write=False):  # noqa: ANN202
            tx = MagicMock()
            tx.fetch = AsyncMock(side_effect=lambda sql, *args: (roles if "graph.new_role_carriers" in sql else locks).append((args, len(calls))) or [])
            tx.execute = AsyncMock(side_effect=lambda sql, *args: calls.append(args))
            await fn(tx)

        provider._q = q
        edge = {"_from": "records/r1", "_to": "users/u1", "edgeType": "OWNED_BY", "origin": "INFERRED", "createdAtTimestamp": 1}
        with bind(OrgContext("org-1", None, "job", "job:test", "t")):
            await provider.replace_records_entity_relations({"r1": [edge, {**edge, "createdAtTimestamp": 2}], "r2": []}, ["users"], "INFERRED")
        assert len(calls) == 1 and locks == [(("org-1", ["r1", "r2"]), 0)]
        assert roles == [(("org-1", ["r1"], ["OWNED_BY"]), 0)]      # the roles the edges bring are noted before the edges
        rows = json.loads(calls[0][1])
        assert [r["doc"]["createdAtTimestamp"] for r in rows] == [2] and calls[0][2] == ["r1", "r2"]

    @pytest.mark.asyncio
    async def test_no_edges_still_clears_the_origin(self) -> None:
        sql, args = await self._run([])
        assert "DELETE FROM" in sql and args[1] == "[]"

    @pytest.mark.asyncio
    async def test_a_missing_record_collection_or_origin_raises_before_any_statement(self) -> None:
        provider = PostgresGraphProvider.__new__(PostgresGraphProvider)
        provider._q = AsyncMock()
        for args in (("", ["users"], "INFERRED", []), ("r1", [], "INFERRED", []), ("r1", ["users"], "", [])):
            with pytest.raises(ValueError, match="needs a record"):
                await provider.replace_record_entity_relations(*args)
        provider._q.assert_not_awaited()


async def test_the_reaper_raises_a_conflict_so_its_caller_runs_it_again(monkeypatch) -> None:
    """A serialization conflict or deadlock aborted the caller's transaction: reported as 0 (success) the caller would commit a dead one."""
    from app.core.db import SerializationConflict
    from app.core.org_context import OrgContext, bind
    p = PostgresGraphProvider(logging.getLogger("t"), MagicMock())

    async def conflict(*_a: object, **_k: object) -> None:
        raise SerializationConflict("could not serialize access")
    monkeypatch.setattr(p, "_q", conflict)
    with bind(OrgContext("org-1", None, "job", "job:t", "t")), pytest.raises(SerializationConflict):
        await p.reap_stale_external_app_relations("app1", transaction="t1")


def test_the_recent_record_keys_are_served_on_postgres() -> None:
    """The empty-name people list (``lookup_recent_people``) asks ``serves`` before it scans, and lists the caller alone where the answer is no."""
    p = PostgresGraphProvider(logging.getLogger("t"), MagicMock())
    assert "get_recent_record_keys" not in unimplemented() and p.serves("get_recent_record_keys")


# ---- the edge key: a field PARALLEL_EDGE_FIELDS names makes an edge of its own -------------------------------------------------------------

def test_an_edge_field_named_for_its_collection_keys_an_edge_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db.postgres import base
    from app.services.graph_db.postgres.base import _ekey

    monkeypatch.delitem(base.PARALLEL_EDGE_FIELDS, "userAppRelation", raising=False)
    assert _ekey("userAppRelation", {"syncState": "COMPLETED", "pinned": True}) == ""      # none named: one edge per pair
    monkeypatch.setitem(base.PARALLEL_EDGE_FIELDS, "userAppRelation", ("pinned", "starred"))
    assert _ekey("userAppRelation", {"syncState": "COMPLETED"}) == ""
    assert _ekey("userAppRelation", {"pinned": None, "starred": False}) == ""             # unset is the plain edge
    assert _ekey("userAppRelation", {"pinned": 0}) == "pinned" and _ekey("userAppRelation", {"starred": 0.0}) == "starred"   # zero is a value
    assert _ekey("userAppRelation", {"pinned": "yes"}) == "pinned"
    assert _ekey("userAppRelation", {"starred": True}) == "starred"
    assert _ekey("userAppRelation", {"pinned": "yes", "starred": True}) == "pinned"        # the first one named
    assert _ekey("belongsTo", {"pinned": "yes"}) == ""                                     # only in the collection that names it
    assert _ekey("permission", {"type": "USER", "pinned": "yes"}) == "USER"                # the collections with keys of their own keep them


OPEN_UNIT = object()


class _OneSnapshot:
    """The store of a listing: every page and record of it is read in one repeatable-read unit."""

    async def run(self, fn, *, isolation: str, **_options: object) -> list:
        assert isolation == "repeatable_read"
        return await fn(OPEN_UNIT)


@pytest.mark.asyncio
async def test_a_group_listing_reads_the_groups_pages_until_it_has_kept_the_limit() -> None:
    from app.core.org_context import OrgContext, bind

    provider = PostgresGraphProvider.__new__(PostgresGraphProvider)
    pages = [
        [{"id": f"a{i:03}", "rec": {}, "keep": i % 2 == 0} for i in range(100)],      # half kept: 50
        [{"id": f"b{i:03}", "rec": {}, "keep": True} for i in range(100)],            # and ten of these have no type
    ]
    calls: list[tuple] = []

    async def lrows(sql: str, *args: object, tx: object, by_key: bool = False) -> list:
        assert tx is OPEN_UNIT
        if sql.startswith("/* pipeshub:graph.listed_records */"):
            assert by_key      # these are seeks: without their settings the planner may read every type edge of the org per record
            return [{"rec": {}, "typ": {}} for i in args[-1] if not i.startswith("b00")]
        assert not by_key      # and the page is the planner's: under those settings it walked the org by key
        calls.append(args)
        assert sql.startswith("/* pipeshub:graph.get_records_by_status_in_group */") and "graph.records_page_by_group($10, $11, $12)" in sql
        return pages[len(calls) - 1]

    provider._lrows, provider._db = lrows, _OneSnapshot()
    with bind(OrgContext("o", None, "job", "job:test", "t")), patch("app.services.graph_db.postgres.lookups._typed", side_effect=lambda rec, typ: rec):
        got = await provider.get_records_by_status("o", "c", None, limit=80, record_group_id="g1", after_key="a")
    assert len(got) == 80
    assert [c[-3:] for c in calls] == [("g1", "a", 100), ("g1", "a099", 100)]      # the next page starts after the last row read, kept or not


@pytest.mark.asyncio
async def test_a_group_page_ending_at_an_id_too_long_for_a_cursor_is_read_by_the_plain_statement() -> None:
    from app.core.org_context import OrgContext, bind

    provider = PostgresGraphProvider.__new__(PostgresGraphProvider)
    group_page = [{"id": f"a{i:03}", "rec": {}, "keep": False} for i in range(99)] + [{"id": "b" * 201, "rec": {}, "keep": False}]
    calls: list[tuple] = []

    async def lrows(sql: str, *args: object, tx: object, by_key: bool = False) -> list:
        assert tx is OPEN_UNIT
        calls.append((sql.split("pipeshub:graph.")[1].split(" ")[0], args))
        assert by_key == (len(calls) == 3)
        return [group_page, [{"id": "c"}], [{"rec": {"id": "c"}, "typ": {}}]][len(calls) - 1]

    provider._lrows, provider._db = lrows, _OneSnapshot()
    with bind(OrgContext("o", None, "job", "job:test", "t")), patch("app.services.graph_db.postgres.lookups._typed", side_effect=lambda rec, typ: rec):
        assert await provider.get_records_by_status("o", "c", None, limit=5, record_group_id="g1", after_key="a") == [{"id": "c"}]
    assert [name for name, _ in calls] == ["get_records_by_status_in_group", "get_records_by_status", "listed_records"]
    assert "a" in calls[1][1]      # from the caller's own cursor, so nothing read so far is lost


class TestCodeFilePrefixScope:
    """A scoped code-file prefix read in the bound org goes through the vetted graph.code_files_by_prefix (CG05); any other is the plain
    statement, where a None filter matches an absent or a null field."""

    @staticmethod
    async def _sent(filters: dict) -> tuple[str, tuple]:
        from app.core.org_context import OrgContext, bind

        provider = PostgresGraphProvider.__new__(PostgresGraphProvider)
        provider.logger = logging.getLogger("t")
        seen: dict = {}

        async def q(fn, transaction, write=False):  # noqa: ANN202
            tx = MagicMock()
            tx.fetch = AsyncMock(side_effect=lambda sql, *args: seen.update(sql=sql, args=args) or [])
            return await fn(tx)

        provider._q = q
        with bind(OrgContext("org-1", None, "job", "job:test", "t")):
            await provider.get_nodes_by_field_prefix("codeFiles", "filePath", "src/", filters=filters, limit=500, return_fields=["_key", "filePath"])
        return seen["sql"], seen["args"]

    @pytest.mark.asyncio
    async def test_the_connector_and_the_group_are_read_by_the_vetted_function(self) -> None:
        sql, args = await self._sent({"orgId": "org-1", "connectorId": "c"})
        assert "graph.code_files_by_prefix" in sql and args == ("c", "", "src/", 500)
        sql, args = await self._sent({"orgId": "org-1", "connectorId": "c", "recordGroupId": "g"})
        assert "graph.code_files_by_prefix" in sql and args == ("c", "g", "src/", 500)

    @pytest.mark.asyncio
    async def test_another_orgs_filter_and_a_none_filter_take_the_plain_statement(self) -> None:
        assert "code_files_by_prefix" not in (await self._sent({"orgId": "org-2", "connectorId": "c"}))[0]       # answers nothing
        sql, _ = await self._sent({"orgId": "org-1", "connectorId": None})
        assert "code_files_by_prefix" not in sql
        assert "CASE WHEN f.v = 'null' THEN coalesce(n.doc->f.k, 'null'::jsonb) <> 'null'::jsonb" in sql
