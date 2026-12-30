"""``PostgresGraphProvider``: the knowledge graph on PostgreSQL (``DATA_STORE=postgres``).

Every node is a row of ``graph.nodes (org_id, coll, id, doc jsonb)`` and every edge a row of ``graph.edges``; ``coll`` is the collection
name the callers use. All reads and writes run in the ambient org (row-level security), through ``app.core.db``.

The provider is composed of one mixin per group of methods, each in its own module: ``identity`` (users, orgs, groups, roles), ``people`` and
``organizations`` (the people and external organisations records name), ``permissions`` (the access check), ``codegraph`` (code links and pipeline stage states), ``graph_import`` (the target of a graph copied from another store, ``GraphImportTarget``) and ``core`` (generic documents and edges). A method no
mixin defines raises ``NotImplementedInPostgres``; ``unimplemented()`` lists them (the coverage list).
"""
from __future__ import annotations

import abc
import functools
from typing import TYPE_CHECKING, Any

from app.core.org_context import instrument_org_methods
from app.services.graph_db.common.record_group_stamp import (
    stamp_generic_record_group_writes,
)
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.postgres.base import NotImplementedInPostgres, PgBase
from app.services.graph_db.postgres.change_log_head import read_change_log_head
from app.services.graph_db.postgres.codegraph import CodeGraphMixin
from app.services.graph_db.postgres.connector_declarations import (
    ConnectorDeclarationsMixin,
)
from app.services.graph_db.postgres.core import CoreMixin
from app.services.graph_db.postgres.delete import DeleteMixin
from app.services.graph_db.postgres.entities import EntityMixin
from app.services.graph_db.postgres.entity_access import EntityAccessMixin
from app.services.graph_db.postgres.entity_reads import EntityReadsMixin
from app.services.graph_db.postgres.explorer import ExplorerMixin
from app.services.graph_db.postgres.graph_import import GraphImportMixin
from app.services.graph_db.postgres.hierarchy import HierarchyMixin, HubMixin
from app.services.graph_db.postgres.identity import IdentityMixin
from app.services.graph_db.postgres.ingest_rows import IngestSourceMixin
from app.services.graph_db.postgres.kb import KbMixin
from app.services.graph_db.postgres.kb_listings import KbListingsMixin
from app.services.graph_db.postgres.kg.guard import instrument_writers
from app.services.graph_db.postgres.kh_browse import KhBrowseMixin
from app.services.graph_db.postgres.kh_listing import KhListingMixin
from app.services.graph_db.postgres.legacy_migrations import LegacyMigrationMixin
from app.services.graph_db.postgres.link_keys import LinkKeysMixin
from app.services.graph_db.postgres.lookups import LookupsMixin
from app.services.graph_db.postgres.organizations import OrganizationsMixin
from app.services.graph_db.postgres.people import PeopleMixin
from app.services.graph_db.postgres.permissions import PermissionsMixin
from app.services.graph_db.postgres.property_sweep import PropertySweepMixin
from app.services.graph_db.postgres.record_filter import RecordFilterMixin
from app.services.graph_db.postgres.record_index_feed import RecordIndexFeedMixin
from app.services.graph_db.postgres.record_query import RecordQueryMixin
from app.services.graph_db.postgres.records import RecordsMixin
from app.services.graph_db.postgres.sync_state import SyncStateMixin
from app.services.graph_db.postgres.taxonomy import TaxonomyMixin
from app.services.graph_db.postgres.trash import TrashMixin

if TYPE_CHECKING:
    from collections.abc import Callable

    from app.services.permissions.ports import StampGraph

__all__ = ["NotImplementedInPostgres", "PostgresGraphProvider", "unimplemented"]

_MIXINS = (CodeGraphMixin, RecordsMixin, LinkKeysMixin, PropertySweepMixin, HierarchyMixin, HubMixin, TrashMixin, LookupsMixin, DeleteMixin, PeopleMixin, OrganizationsMixin, IdentityMixin, PermissionsMixin, KbMixin, KbListingsMixin, KhBrowseMixin, KhListingMixin, SyncStateMixin, EntityMixin, EntityReadsMixin, EntityAccessMixin, TaxonomyMixin, LegacyMigrationMixin, ExplorerMixin, RecordFilterMixin, RecordIndexFeedMixin, RecordQueryMixin, ConnectorDeclarationsMixin, IngestSourceMixin, GraphImportMixin, CoreMixin)
for _m in _MIXINS:
    instrument_org_methods(_m)  # the interface does it for methods a subclass defines itself, not for inherited ones
    stamp_generic_record_group_writes(_m)  # a generic write that sets a record's recordGroupId stamps the group's repoKey
    instrument_writers(_m)  # the kg registry's guard names the provider method that writes the graph: outside the stamp, whose own write is that method's too


class PostgresGraphProvider(*_MIXINS, PgBase, IGraphDBProvider):
    captures_writes = False      # the copy's target, never its source
    stage_states_by_org = True      # org_id is part of every row's key
    transaction_sees_later_commits = True      # write transactions are read committed
    ENTITY_INDEX_PAGE_ORDER = "c"      # records page in byte order (the vetted connector page), not the database's default collation
    record_rows_max = 10_000      # its listing reads more per readable document than the other stores (record rows' "too broad" bound)
    kh_grants_per_connector = True      # a global listing's page reads its grants itself (from kg when it holds them current: ``kh_pages_read_grants``)
    kh_skip_rows = 1000      # a connector page's cost is its fixed part (state, access classes) more than its rows: read the rows before a numbered page in few reads
    kh_dates_non_numbers_as_zero = False      # the listing dates every row by kg.records created_ms / updated_ms (``listing_ts``): its own date first; no non-number is stored

    async def change_log_head(self, org_id: str) -> int | None:
        return await read_change_log_head(self, org_id)

    def serves(self, method: str) -> bool:
        """See :meth:`IGraphDBProvider.serves`: every method but the ones still stubbed or refused."""
        return method not in _STUBBED and method not in _REFUSED

    def permission_stamp_graph(self) -> "StampGraph":
        """Not served yet: scope fields stay on the stale marker here and no sweep starts (`graph_serves_scope_fields` asks `serves`)."""
        raise NotImplementedInPostgres("PostgresGraphProvider.permission_stamp_graph is not implemented")


_STUBBED: set[str] = set()
#: Concrete interface methods this provider overrides only to refuse (`NotImplementedInPostgres`).
_REFUSED = frozenset({"permission_stamp_graph"})


def unimplemented() -> list[str]:
    """Interface methods this provider still stubs, for the coverage test."""
    return sorted(_STUBBED)


def _stub(name: str) -> Callable:
    @functools.wraps(getattr(IGraphDBProvider, name))      # the interface's signature and docs: callers read parameters off the class
    async def stub(self: Any, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        raise NotImplementedInPostgres(f"PostgresGraphProvider.{name} is not implemented")
    stub.__isabstractmethod__ = False                       # wraps copied the abstract marker
    return stub


for _n in sorted(IGraphDBProvider.__abstractmethods__):
    if getattr(getattr(PostgresGraphProvider, _n), "__isabstractmethod__", False):
        setattr(PostgresGraphProvider, _n, _stub(_n))
        _STUBBED.add(_n)
abc.update_abstractmethods(PostgresGraphProvider)
