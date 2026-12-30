"""Typed view contracts shared by navigator, resolver, and views.

These models define the shape of data produced by the navigator/resolver
and consumed by the flat-text renderer in views.py.
No I/O — pure Pydantic models.
"""

from __future__ import annotations

from collections.abc import Callable  # noqa: TC003 - pydantic reads it at runtime

from pydantic import BaseModel, Field


class NodeRef(BaseModel):
    """Minimal identity reference for a graph node."""

    id: str
    name: str
    node_type: str          # app | recordGroup | folder | record
    sub_type: str | None    # e.g. TICKET, CONFLUENCE_PAGE, PROJECT, COLLECTION
    is_record: bool         # True when node_type is record or folder
    # A stand-in for a parent that was never synced: it can be browsed through, but nobody can open it.
    is_placeholder: bool = Field(default=False, exclude=True)

    @property
    def display_id_label(self) -> str:
        """Label to use when printing the node id in output."""
        return "Record ID" if self.is_record else "Node ID"


# How the `detail` of a mail listed around an opened one starts: the mails of its
# thread come before (EARLIER) or after (LATER) it, each side oldest first.
EARLIER_IN_THREAD = "earlier in this mail thread"
LATER_IN_THREAD = "later in this mail thread"


class NodeRow(NodeRef):
    """A row in a listing — extends NodeRef with display detail."""

    has_children: bool
    detail: str | None      # e.g. size, indexing status, relationship type
    web_url: str | None = None
    indexing_status: str | None = None
    # Source-system timestamps (epoch ms), when known — e.g. when a file was
    # created/modified in Google Drive, not when PipesHub indexed it. None
    # when the underlying NodeItem/dict didn't carry one (e.g. related-record
    # rows from get_linked_records, which don't project timestamps).
    source_created_at: int | None = None
    source_modified_at: int | None = None
    # A knowledge-base file: its listing dates are upload times.
    upload_dated: bool = False
    # 1-based nesting depth from the navigated parent. 1 for a plain
    # depth=1 listing and for the top level of a depth>=2 flat-descendants
    # listing; 2/3 for deeper rows, backfilled via get_node_depths_batch().
    level: int = 1
    context_summary: str | None = None


class PaginationInfo(BaseModel):
    """Pagination envelope."""

    page: int | None                # None on a page reached by cursor: it has a position (`start_index`), not a number
    limit: int
    total: int
    # `total` is a lower bound: the listing stopped counting at a cap.
    total_capped: bool = False
    has_next: bool
    has_prev: bool
    # Pass back as `cursor` for the next page; None when there is none, or nothing could sign one.
    next_cursor: str | None = None
    # 1-based position of the page's first row in the listing, when the listing says it.
    start_index: int | None = None


class NavigationView(BaseModel):
    """The complete view for one navigate() call."""

    current: NodeRef | None         # None at root
    breadcrumbs: list[NodeRef]      # root → parent (not including current)
    rows: list[NodeRow]             # children / items to display
    related: list[NodeRow]          # cross-reference edges (non-containment)
    pagination: PaginationInfo | None
    web_url: str | None
    indexing_status: str | None
    connector: str | None
    # Record.to_llm_context() for the current node when it is a record —
    # the type-specific metadata (ticket status, assignee, priority, dates)
    # the node-access projection does not carry. Same field and rendering
    # as LookupMatch.context_block.
    context_block: str | None = None
    # The node's source is still being prepared (its copy is not finished): nothing could be listed yet, which is not the same as no children.
    preparing: bool = False
    # The rows were narrowed after the page was read (the turn's people): the page's totals and positions are not
    # theirs, so they are not shown.
    rows_filtered: bool = False
    # How many levels the listing covers: its next call has to ask for as many.
    depth: int = 1
    # The rows are direct children alone: what lies below them is on no page of the listing.
    direct: bool = Field(default=False, exclude=True, repr=False)
    # Set where the agent reads the page: the call that counts what lies below its rows too, "" where there is none.
    counts_all: str | None = Field(default=None, exclude=True, repr=False)
    # Row id -> the cursor that goes on after that row (``KnowledgeHubNodesResponse.cursor_after``).
    cursor_after: Callable[[str], str | None] | None = Field(default=None, exclude=True, repr=False)
    # Set where the agent reads the page: the list's filters, limit and depth as its call writes them ("" for none), which
    # every call printed for another page of it repeats. That the list goes on is then the answer's last line too, not
    # only one hint among the others.
    list_arguments: str | None = Field(default=None, exclude=True, repr=False)
    # A line above the page, for the agent (``ListingPages.said_first``).
    said_first: str = Field(default="", exclude=True, repr=False)


class LookupMatch(BaseModel):
    """A single resolved record from lookup_record."""

    id: str                         # record _key (= Record ID)
    name: str
    record_type: str | None
    connector_name: str | None
    web_url: str | None
    indexing_status: str | None
    identifier_used: str            # which input identifier produced this
    external_id: str | None = None      # PA-1787, Confluence page id, Drive file id
    context_block: str | None = None    # Record.to_llm_context() output


class LookupResult(BaseModel):
    """Complete result of one lookup_record() call."""

    matches: list[LookupMatch]
    ambiguous: bool                 # True when >1 accessible record for same identifier
    not_found_identifiers: list[str]
    # Per-identifier labels of what was searched (for actionable miss messages)
    searched_connectors: dict[str, list[str]] = {}
