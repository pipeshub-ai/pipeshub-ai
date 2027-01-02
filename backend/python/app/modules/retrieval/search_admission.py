"""What one search admits as a hit, apart from relevance: ``SearchAdmission``.

``RetrievalService.search_with_filters`` builds one from the request and admits its own hits through ``admit``.
``admit(vrids)`` answers, for any virtual record ids, the records this request would admit if they matched, by
the same checks the search's hits go through:

- the scope the request was read with: the graph filters (apps and knowledge bases, taxonomy terms, a strict
  scope, a connection limit already folded into them), its time range and the apps left out for this user
  (applied where the scope is read: an app left out always takes the record-id path, whose enumerated scope
  omits it);
- the caller's own narrowing (``caller_vrids``: ``virtual_record_ids_from_tool``, narrowed by ``entityFilters``), and
  the vector narrowing to record ids (``narrowed_vrids``); a vector narrowing on a field the access check's rows do not
  hold bounds the admission a review is handed to the search's own hits (``handed_over``);
  a cache pin (``cache_pin``) is kept apart and never narrows what ``admit`` answers;
- the selection and allow-list scopes and the requested connectors, which bound the copy that is cited;
- on the record-id path, the enumerated scope (own access, or own access joined with publications and, for a
  search on a caller's behalf, bounded by the caller), the one access check on each record, the caller's own
  check, and the publications within the scopes;
- on the container path, the one access check under the requested connectors and scopes.

``admit`` raises ``PermissionVerificationUnavailableError`` when the graph cannot answer; it never answers
"nothing admitted" for an outage.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from app.modules.retrieval.retrieval_service import RetrievalService
    from app.modules.retrieval.selection_scope import SelectionScope
    from harness_core.knowledge.publications import Publication


@dataclass(frozen=True)
class Admitted:
    """``records``: each admitted virtual record id with the record to cite; ``published``: those of them only a
    publication discloses, with it; ``copies``: the records admitted for each of them (the cited one among them),
    for a caller that must name a specific copy. On the container path that is every admitted copy; on the record-id
    path the scope names one record per virtual record id, so it is the cited one alone."""

    records: dict[str, str] = field(default_factory=dict)
    published: dict[str, Publication] = field(default_factory=dict)
    copies: dict[str, tuple[str, ...]] = field(default_factory=dict)


class SearchReview:
    """Where a search keeps the answer of the review it ran beside itself (``edition_services.review_search``), once
    the search accepted it: given by the review's deadline. Empty when there was no review, or its answer came late,
    failed or was never given. Read by whatever reviews the call's results (``ReviewAdmission.search_reviews``)."""

    __slots__ = ("answer",)

    def __init__(self) -> None:
        self.answer: Any = None


def _as_hits(vrids: Iterable[str]) -> list[dict[str, Any]]:
    return [{"metadata": {"virtualRecordId": vrid}} for vrid in vrids]


@dataclass(frozen=True)
class SearchAdmission:
    org_id: str
    user_id: str
    user_key: str
    #: The graph filters the scope was read with (``_graph_filters`` of the request, after a selection).
    filters: Mapping[str, Any] = field(default_factory=dict)
    time_range: Mapping[str, int] | None = None
    #: The selection's and the allow-lists' scopes: a cited copy lies inside every one.
    scopes: tuple[SelectionScope, ...] = ()
    #: The connectors the request asked for (``requested_scope_ids`` of its filters); None: not narrowed.
    connector_ids: tuple[str, ...] | None = None
    #: The caller's own narrowing (after ``entityFilters``); None does not narrow.
    caller_vrids: frozenset[str] | None = None
    #: The vector query is narrowed to these virtual record ids: nothing outside can be a hit, so
    #: nothing outside is admitted. None does not narrow.
    narrowed_vrids: frozenset[str] | None = None
    #: A vector narrowing on a field no access-check row holds (``retrieval_service._narrowing_unchecked``): the search's
    #: own hits satisfy it, the query was held to it; ``handed_over`` bounds the admission to them.
    unchecked_narrowing: bool = False
    #: A cache's pin on the hits. Kept apart: it never narrows what ``admit`` answers.
    cache_pin: frozenset[str] | None = None
    #: The request's entityFilters, as given (their match is already in ``caller_vrids``).
    entity_filters: Any = None
    strict_scope: bool = False
    #: A search on a caller's behalf: the caller (``caller_user_id``) bounds what the principal's access admits.
    caller_user_id: str | None = None
    caller_bound: bool = False
    #: Under people the enumerated scope is the reader-checked map: a hit counts only through the very record it
    #: names, never through another copy of its content (``RetrievalService._keep_permitted_hits``).
    record_exact: bool = False
    #: The record-id path: the enumerated ``{vrid: recordId}`` scope and what of it publications disclose.
    #: None on the container path.
    enumerated: Mapping[str, str] | None = None
    published_via: Mapping[str, Publication] = field(default_factory=dict)
    #: The container path's connectors (the containers' echo of the requested scope).
    container_connector_ids: frozenset[str] | None = None
    _service: RetrievalService | None = field(default=None, repr=False, compare=False)
    #: The search's own review, once accepted (``SearchReview``).
    review: SearchReview = field(default_factory=SearchReview, repr=False, compare=False)

    @property
    def uses_record_ids(self) -> bool:
        return self.enumerated is not None

    def on_record_ids(
        self, enumerated: Mapping[str, str], published_via: Mapping[str, Publication] | None = None,
    ) -> SearchAdmission:
        return dataclasses.replace(self, enumerated=enumerated, published_via=dict(published_via or {}))

    def on_containers(self, connector_ids: frozenset[str] | None) -> SearchAdmission:
        return dataclasses.replace(
            self, enumerated=None, published_via={}, container_connector_ids=connector_ids,
        )

    def handed_over(self, hits: Iterable[str]) -> SearchAdmission:
        """This admission as the search hands it to a review, once ``hits`` (the virtual record ids it admitted) are
        known. Under an unchecked narrowing only those hits are known to satisfy the vector condition, so it admits
        nothing else; otherwise it is unchanged."""
        if not self.unchecked_narrowing:
            return self
        bound = frozenset(hits)
        if self.narrowed_vrids is not None:
            bound &= self.narrowed_vrids
        return dataclasses.replace(self, narrowed_vrids=bound, unchecked_narrowing=False)

    def _asked(self, vrids: Iterable[str]) -> list[str]:
        asked = list(dict.fromkeys(v for v in vrids if isinstance(v, str) and v))
        if self.caller_vrids is not None:
            asked = [v for v in asked if v in self.caller_vrids]
        if self.narrowed_vrids is not None:
            asked = [v for v in asked if v in self.narrowed_vrids]
        return asked

    async def admit(self, vrids: Iterable[str]) -> Admitted:
        service = self._service
        if service is None:
            raise RuntimeError("a SearchAdmission is built by the search that uses it")
        asked = self._asked(vrids)
        if self.enumerated is None:
            if not asked:
                return Admitted()
            check = await service.graph_provider.check_access(
                self.user_key or "", self.org_id, virtual_record_ids=asked, indexed_only=True,
                connector_ids=self.container_connector_ids, scopes=self.scopes,
            )
            return Admitted(
                records=dict(check.records_by_vrid),
                copies={vrid: tuple(ids) for vrid, ids in check.all_records_by_vrid.items()},
            )
        enumerated = self.enumerated
        hits = _as_hits(v for v in asked if v in enumerated)
        # Own access is decided record by record by the one access check, within every scope; what a
        # publication discloses is not the reader's own and is admitted apart.
        records = await service._keep_permitted_hits(
            hits,
            {vrid: rid for vrid, rid in enumerated.items() if vrid not in self.published_via},
            self.user_key, self.org_id,
            scope_connector_ids=self.connector_ids,
            scopes=self.scopes,
            record_exact=self.record_exact,
        )
        if self.caller_bound:
            records = await service._within_caller_access(
                records, self.caller_user_id, self.org_id, record_exact=self.record_exact,
            )
        published = await service._published_hits(
            hits, enumerated, self.published_via, self.scopes, self.org_id,
        )
        records.update({vrid: enumerated[vrid] for vrid in published})
        return Admitted(
            records=records, published=published, copies={vrid: (rid,) for vrid, rid in records.items()},
        )


__all__ = ["Admitted", "SearchAdmission"]
