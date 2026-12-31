"""find_records' ``inside`` condition and the extension hook it is built on.

Every case registers ``inside`` alone, whatever the build's
``edition_config`` registers; ``test_edition_hook_defaults`` pins the default.

The records below are a shared drive: folders and pages stored as
PARENT_CHILD trees, a comment and a ticket hanging off them, and one file
filed in two folders. ``Drive`` answers the provider calls the engine makes
and walks as the pushdown says; the engine's own access check decides what
the viewer may open (``may_open``)."""

from __future__ import annotations

import logging
from typing import Any
from unittest.mock import MagicMock

import pytest
from pydantic import ValidationError

from app import edition_config
from app.agents.actions.knowledge_graph.ops.record_query import (
    NO_MATCHES_MSG,
    added_aggregates_text,
    added_conditions_text,
    aggregate_ops,
    render,
)
from app.models.entities import RecordType
from app.modules.retrieval import entity_permissions as access_module
from app.modules.retrieval.entity_permissions import EntityAccessContext
from app.modules.retrieval.record_query import engine, extensions
from app.modules.retrieval.record_query.engine import run_record_query
from app.modules.retrieval.record_query.evaluate import settle
from app.modules.retrieval.record_query.extensions import (
    MAX_WALK_DEPTH,
    RecordQueryExtension,
    Resolution,
    Walk,
)
from app.modules.retrieval.record_query.inside import (
    CONTENT_RECORD_TYPES,
    INSIDE,
    InsideValue,
)
from app.modules.retrieval.record_query.model import FieldCondition, RecordQuery
from app.modules.retrieval.record_query.pushdown import pushdown
from app.services.graph_db.common.record_query_rows import (
    CandidateKey,
    RecordCandidates,
    WalkEdge,
    bounded_walk,
    matches_nothing,
)
from app.services.graph_db.postgres.provider import PostgresGraphProvider
from app.services.graph_db.postgres.record_query import _walk_level

VIEWER = EntityAccessContext(
    org_id="org", user_key="viewer", app_level_app_ids=frozenset(), record_level_app_ids=frozenset({"drive"}),
    record_group_ids=frozenset(), app_names={"drive": "Drive"},
)

# path: record type. A record's parent is the path above it; "Shared/Q3 plan.xlsx" is also filed under
# "Finance" (SECOND_PARENTS).
TREE: dict[str, str] = {
    "Legal": "FILE",
    "Legal/MSA.pdf": "FILE",
    "Legal/2026": "FILE",
    "Legal/2026/NDA Acme.pdf": "FILE",
    "Legal/2026/NDA Globex.pdf": "FILE",
    "Legal/2026/Archive": "FILE",
    "Legal/2026/Archive/Old NDA.pdf": "FILE",
    "Legal/Handbook": "CONFLUENCE_PAGE",
    "Legal/Handbook/Signing": "CONFLUENCE_PAGE",
    "Legal/Handbook/Review comment": "COMMENT",
    "Legal/Renewal ticket": "TICKET",
    "Legal/Renewal ticket/Quote.pdf": "FILE",
    "Board": "FILE",
    "Board/Minutes.docx": "FILE",
    "Finance": "FILE",
    "Shared": "FILE",
    "Shared/Q3 plan.xlsx": "FILE",
}
SECOND_PARENTS = [("Finance", "Shared/Q3 plan.xlsx")]


def _parent(path: str) -> str | None:
    return path.rsplit("/", 1)[0] if "/" in path else None


class Drive:
    """The provider calls a record query makes, over ``TREE``. It decides
    nothing about access: it walks PARENT_CHILD into the pushed record types,
    one level past the depth, and keeps at most ``walk_cap`` records."""

    def __init__(self, walk_cap: int = 1_000) -> None:
        self.rows = {path: self._row(path, kind, n) for n, (path, kind) in enumerate(TREE.items())}
        self.edges = [(_parent(p), p) for p in TREE if _parent(p)] + SECOND_PARENTS
        self.walk_cap = walk_cap
        self.walks: list[dict[str, Any]] = []

    @staticmethod
    def _row(path: str, kind: str, n: int) -> dict[str, Any]:
        return {"_key": path, "recordName": path.rsplit("/", 1)[-1], "recordType": kind, "connectorName": "DRIVE",
                "connectorId": "drive", "recordGroupId": "shared-drive", "createdAt": 1, "updatedAt": 100 + n,
                "ticket": None, "people": [], "organizations": [], "links": []}

    def _walk(self, spec: dict[str, Any], cap: int) -> tuple[tuple[WalkEdge, ...], bool]:
        self.walks.append(spec)
        edges: list[WalkEdge] = []
        frontier = set(spec["ids"])
        for _ in range(spec["depth"] + 1):
            step = [WalkEdge(child, parent, "drive") for parent, child in self.edges
                    if parent in frontier and self.rows[child]["recordType"] in spec["record_types"]]
            edges += step
            frontier = {e.id for e in step}
        return bounded_walk(list(spec["ids"]), edges, min(cap, self.walk_cap))

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        pushed = kw["pushdown"]
        if matches_nothing(pushed):
            return RecordCandidates()
        rows = list(self.rows.values())
        walk, capped = (), False
        if "walk" in pushed:
            walk, capped = self._walk(pushed["walk"], kw["scan_cap"])
            rows = [r for r in rows if r["_key"] in {e.id for e in walk}]
        if "record_types" in pushed:
            rows = [r for r in rows if r["recordType"] in pushed["record_types"]]
        rows.sort(key=lambda r: (-r["updatedAt"], r["_key"]))
        return RecordCandidates([CandidateKey(r["_key"], r["updatedAt"]) for r in rows], walk=walk,
                                walk_capped=capped)

    async def get_record_query_rows(self, org_id: str, *, admitted: Any, **kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        record_ids = list(admitted.ids)
        return [dict(self.rows[k]) for k in record_ids if k in self.rows]


INSIDE_ONLY = ("app.modules.retrieval.record_query.inside:INSIDE",)
ATTACHED_TO_PATH = "app.modules.retrieval.record_query.attached:ATTACHED_TO"


@pytest.fixture(autouse=True)
def _inside_only_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edition_config, "record_query_extensions", INSIDE_ONLY)
    extensions.registry.cache_clear()
    yield
    extensions.registry.cache_clear()


@pytest.fixture
def may_open(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """What the viewer may open: every record unless a test takes some away."""
    readable = set(TREE)

    async def admitted(provider: object, context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        return frozenset(k for k in keys if k in readable)

    monkeypatch.setattr(engine, "admitted_node_ids", admitted)
    monkeypatch.setattr(access_module, "admitted_node_ids", admitted)
    return readable


def inside(root: str, *more: dict[str, Any], **value: Any) -> RecordQuery:  # noqa: ANN401
    return RecordQuery.model_validate({"where": [{"inside": {"id": root, **value}}, *more], "limit": 50})


async def found(query: RecordQuery, drive: Drive | None = None) -> tuple[set[str], int, list[str]]:
    result = await run_record_query(drive or Drive(), VIEWER, query)
    return {r["record_id"] for r in result.rows}, result.total, result.notes


# ---------------------------------------------------------------- what the model is offered


def test_inside_and_attached_to_register_one_condition_each_and_no_aggregate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edition_config, "record_query_extensions", (*INSIDE_ONLY, ATTACHED_TO_PATH))
    extensions.registry.cache_clear()
    assert list(extensions.registry().conditions) == ["inside", "attached_to"]
    assert aggregate_ops() == ["count", "sum", "min", "max", "avg"] and added_aggregates_text() == ""


def test_each_added_condition_is_one_short_item_of_the_where_description(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edition_config, "record_query_extensions", (*INSIDE_ONLY, ATTACHED_TO_PATH))
    extensions.registry.cache_clear()
    text = added_conditions_text()
    assert text.startswith('{"inside": {"id": record id')
    # The where description goes out with every find_records offer; a condition explains the rest in its result line.
    for condition in extensions.registry().conditions.values():
        assert len(condition.description) <= 140, condition.name
    assert len(text) <= 240


def test_with_no_extension_registered_inside_is_an_unknown_condition(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edition_config, "record_query_extensions", ())
    extensions.registry.cache_clear()
    with pytest.raises(ValidationError):
        inside("Legal")
    assert added_conditions_text() == ""


@pytest.mark.parametrize("where", [
    [{"inside": "Legal"}],
    [{"inside": {"id": ""}}],
    [{"inside": {"id": "Legal", "depth": 0}}],
    [{"inside": {"id": "Legal", "depth": MAX_WALK_DEPTH + 1}}],
    [{"inside": {"id": "Legal", "recursive": True}}],
    [{"not": {"inside": {"id": "Legal"}}}],
    [{"any_of": [{"inside": {"id": "Legal"}}, {"inside": {"id": "Board"}}]}],
    [{"inside": {"id": "Legal"}}, {"inside": {"id": "Board"}}],
])
def test_inside_is_refused_unless_it_is_one_top_level_object(where: list[Any]) -> None:
    with pytest.raises(ValidationError):
        RecordQuery.model_validate({"where": where})


def test_a_query_round_trips_as_written_and_shortened_ids_resolve_in_place() -> None:
    query = inside("Legal", depth=2)
    assert query.model_dump(by_alias=True, exclude_none=True)["where"] == [{"inside": {"id": "Legal", "depth": 2}}]
    (cond,) = INSIDE.conditions
    value = InsideValue(id="r1", depth=3)
    assert cond.record_ids(value) == ["r1"]
    assert cond.with_record_ids(value, ["Legal"]) == InsideValue(id="Legal", depth=3)


def test_a_name_taken_twice_or_by_the_record_query_fails_loudly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edition_config, "record_query_extensions", ("a:INSIDE", "b:INSIDE"))
    monkeypatch.setattr(extensions, "_load", lambda path: INSIDE)
    extensions.registry.cache_clear()
    with pytest.raises(ValueError, match="'inside' is declared twice"):
        extensions.registry()

    class Field:
        name = "field"

    monkeypatch.setattr(extensions, "_load", lambda path: RecordQueryExtension(conditions=(Field(),)))
    extensions.registry.cache_clear()
    with pytest.raises(ValueError, match="'field' is declared twice"):
        extensions.registry()


# ---------------------------------------------------------------- what the walk enters


def test_content_types_are_record_types_and_exclude_conversation_and_work() -> None:
    assert CONTENT_RECORD_TYPES <= {t.value for t in RecordType}
    assert not CONTENT_RECORD_TYPES & {"COMMENT", "INLINE_COMMENT", "MESSAGE", "MAIL", "TICKET", "PROJECT",
                                       "RELEASE", "ITERATION", "PULL_REQUEST", "TASK", "DEAL", "CASE"}


@pytest.mark.usefixtures("may_open")
async def test_the_pushed_walk_starts_at_the_root_and_names_the_content_types() -> None:
    drive = Drive()
    await run_record_query(drive, VIEWER, inside("Legal", depth=3))
    (spec,) = drive.walks
    assert spec == {"ids": ["Legal"], "link_relations": [], "depth": 3, "record_types": sorted(CONTENT_RECORD_TYPES),
                    "link_direction": "any", "root_children": True, "max_nodes": extensions.MAX_WALK_NODES,
                    "containment": ["PARENT_CHILD", "ATTACHMENT"]}


def test_before_it_resolves_the_condition_selects_nothing() -> None:
    assert matches_nothing(pushdown(inside("Legal")))


# ---------------------------------------------------------------- what it counts


@pytest.mark.usefixtures("may_open")
async def test_a_folder_holds_its_files_sub_folders_and_pages_at_every_depth() -> None:
    ids, total, notes = await found(inside("Legal"))
    assert ids == {"Legal/MSA.pdf", "Legal/2026", "Legal/2026/NDA Acme.pdf", "Legal/2026/NDA Globex.pdf",
                   "Legal/2026/Archive", "Legal/2026/Archive/Old NDA.pdf", "Legal/Handbook", "Legal/Handbook/Signing"}
    assert total == 8
    assert notes == ["Inside Legal: 8 records found, 3 levels down; counts sub-items reachable through records you "
                     "can open (comments, messages and tickets are not content and are not counted)."]


@pytest.mark.usefixtures("may_open")
async def test_a_comment_or_ticket_is_not_content_and_the_walk_does_not_pass_through_one() -> None:
    ids, _, _ = await found(inside("Legal"))
    assert "Legal/Handbook/Review comment" not in ids
    assert not {"Legal/Renewal ticket", "Legal/Renewal ticket/Quote.pdf"} & ids


@pytest.mark.usefixtures("may_open")
async def test_depth_one_is_what_lies_directly_inside_and_says_more_lies_deeper() -> None:
    ids, total, notes = await found(inside("Legal", depth=1))
    assert ids == {"Legal/MSA.pdf", "Legal/2026", "Legal/Handbook"} and total == 3
    assert notes == ["Inside Legal: 3 records found, 1 level down; content more than 1 level down is not counted "
                     "(comments, messages and tickets are not content and are not counted)."]


@pytest.mark.usefixtures("may_open")
async def test_inside_combines_with_the_record_querys_own_conditions() -> None:
    pages = {"field": "record_type", "in": ["CONFLUENCE_PAGE"]}
    ids, total, _ = await found(inside("Legal", pages))
    assert ids == {"Legal/Handbook", "Legal/Handbook/Signing"} and total == 2


@pytest.mark.usefixtures("may_open")
async def test_a_file_filed_in_two_folders_is_inside_both_and_counted_once() -> None:
    assert (await found(inside("Finance")))[:2] == ({"Shared/Q3 plan.xlsx"}, 1)
    assert (await found(inside("Shared")))[:2] == ({"Shared/Q3 plan.xlsx"}, 1)


# ---------------------------------------------------------------- what it never shows


async def test_a_sub_folder_the_viewer_cannot_open_hides_everything_within_it(may_open: set[str]) -> None:
    may_open.discard("Legal/2026")
    ids, total, notes = await found(inside("Legal"))
    assert ids == {"Legal/MSA.pdf", "Legal/Handbook", "Legal/Handbook/Signing"} and total == 3
    assert notes[0].startswith("Inside Legal: 3 records found, 2 levels down")


async def test_a_root_the_viewer_cannot_open_reads_as_an_id_that_names_nothing(may_open: set[str]) -> None:
    may_open.discard("Board")
    drive = Drive()
    hidden = await run_record_query(drive, VIEWER, inside("Board"))
    unknown = await run_record_query(drive, VIEWER, inside("no such folder"))
    assert (hidden.total, hidden.rows, hidden.notes) == (unknown.total, unknown.rows, unknown.notes) == (0, [], [])
    assert drive.walks == [], "no walk starts below a root the viewer cannot open"
    assert render(inside("Board"), hidden).splitlines()[0] == NO_MATCHES_MSG


@pytest.mark.usefixtures("may_open")
async def test_a_walk_its_cap_stopped_is_approximate_and_says_so() -> None:
    result = await run_record_query(Drive(walk_cap=2), VIEWER, inside("Legal"))
    assert result.approximate is True and result.total == 2
    assert "approximate: the walk stopped at its limit" in result.notes[0]


# ---------------------------------------------------------------- a walk that follows links


class _Linked:
    """A condition for the hook's own contract (the default configuration adds none): a walk from a
    readable root that also follows the root's LINKED_TO links, one hop."""

    name = "linked_from"
    model = InsideValue
    description = ""

    async def resolve(self, value: InsideValue, ctx: extensions.ResolveContext) -> Resolution:
        if not await ctx.read_rows([value.id]):
            return Resolution()
        return Resolution(walk=Walk((value.id,), CONTENT_RECORD_TYPES, value.depth, ("LINKED_TO",)))

    def record_ids(self, value: InsideValue) -> list[str]:
        return [value.id]

    def with_record_ids(self, value: InsideValue, ids: list[str]) -> InsideValue:
        return value.model_copy(update={"id": ids[0]})

    def summary(self, value: InsideValue, resolution: Resolution, walk: Any) -> str | None:  # noqa: ANN401
        return None


@pytest.fixture
def linked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edition_config, "record_query_extensions", ("x:LINKED",))
    monkeypatch.setattr(extensions, "_load", lambda path: RecordQueryExtension(conditions=(_Linked(),)))
    extensions.registry.cache_clear()


def linked_from(root: str, **value: Any) -> RecordQuery:  # noqa: ANN401
    return RecordQuery.model_validate({"where": [{"linked_from": {"id": root, **value}}]})


@pytest.mark.usefixtures("may_open", "linked")
async def test_a_walk_hands_its_link_relations_to_the_provider() -> None:
    drive = Drive()
    await run_record_query(drive, VIEWER, linked_from("Legal", depth=2))
    (spec,) = drive.walks
    assert spec == {"ids": ["Legal"], "link_relations": ["LINKED_TO"], "depth": 2,
                    "record_types": sorted(CONTENT_RECORD_TYPES), "link_direction": "any", "root_children": True,
                    "max_nodes": extensions.MAX_WALK_NODES,
                    "containment": ["PARENT_CHILD", "ATTACHMENT"]}


async def test_a_walk_from_a_root_the_viewer_cannot_open_follows_no_link(
    may_open: set[str], linked: None,
) -> None:
    may_open.discard("Legal")
    drive = Drive()
    result = await run_record_query(drive, VIEWER, linked_from("Legal"))
    assert (result.total, result.rows, drive.walks) == (0, [], [])


# ---------------------------------------------------------------- the hook's aggregates


class _FirstName:
    """An aggregate for the hook's own contract (the default configuration adds none):
    the alphabetically first record name among the rows it is given."""

    op = "first_name"
    description = '{"op": "first_name"} names the alphabetically first match.'

    def check_field(self, field_name: str | None) -> None:
        if field_name is not None:
            raise ValueError("first_name takes no field")

    def compute(self, query: RecordQuery, rows: list[dict[str, Any]], *, grouped: bool) -> str | None:
        return min((r["recordName"] for r in rows), default=None)

    def render(self, value: str, kind: str, *, grouped: bool) -> list[str]:
        return [f"first {value}" if grouped else f"first name: {value} ({kind})"]


async def test_an_added_aggregate_sees_only_rows_the_viewer_may_open(
    monkeypatch: pytest.MonkeyPatch, may_open: set[str],
) -> None:
    monkeypatch.setattr(edition_config, "record_query_extensions", ("x:FIRST",))
    monkeypatch.setattr(extensions, "_load", lambda path: RecordQueryExtension(aggregates=(_FirstName(),)))
    extensions.registry.cache_clear()
    assert "first_name" in aggregate_ops()
    with pytest.raises(ValidationError, match="first_name takes no field"):
        RecordQuery.model_validate({"aggregate": {"op": "first_name", "field": "amount"}})
    # "2026" sorts first; hidden, it is never named.
    may_open.discard("Legal/2026")
    query = RecordQuery.model_validate({"where": [{"field": "record_type", "in": ["FILE"]}],
                                        "aggregate": {"op": "first_name"}})
    result = await run_record_query(Drive(), VIEWER, query)
    assert result.extension_value == "Archive"
    assert "first name: Archive (exact)" in render(query, result)


def test_the_edges_an_extension_resolved_to_are_read_whole() -> None:
    query = inside("Legal")
    person = RecordQuery.model_validate({"where": [{"person": {"role": "assignee", "ids": ["ravi"]}}]}).where[0]
    query.where[0].resolve(Resolution(conditions=(person,)))
    assert pushdown(query)["facts"]["people"] == ["ravi"]


def test_each_condition_an_extension_resolved_to_must_hold_on_its_own() -> None:
    """Whether the file is about Acme is not known yet, and we keep no labels of files: no match either way."""
    query = inside("Legal")
    query.where[0].resolve(Resolution(conditions=tuple(RecordQuery.model_validate(
        {"where": [{"organization": {"ids": ["acme"]}}, {"field": "labels", "in": ["x"]}]}).where)))
    verdict = settle(query.where, {**Drive._row("Legal/MSA.pdf", "FILE", 0), "extractionStatus": "NOT_STARTED"})
    assert (verdict.value, verdict.never_carried, verdict.unknown_fields) == (False, {"labels"}, set())


# ---------------------------------------------------------------- PostgreSQL


def test_postgresql_walks_inside_a_folder_with_every_value_bound() -> None:
    query = inside("Legal")
    query.where[0].resolve(Resolution(walk=Walk(("Legal",), CONTENT_RECORD_TYPES, MAX_WALK_DEPTH)))
    walk = pushdown(query)["walk"]
    sql, args = _walk_level(walk, walk["ids"], 7, first=True)
    assert args == [["Legal"], sorted(CONTENT_RECORD_TYPES), 7, walk["containment"]]
    assert not [v for v in ("Legal", *CONTENT_RECORD_TYPES, *walk["containment"]) if v in sql]
    assert PostgresGraphProvider(logging.getLogger("test"), MagicMock()).serves("get_record_query_candidates")


class _Names:
    """A condition that reads some records and walks from others: what it did not read, the engine reads."""

    name = "names"
    model = InsideValue
    description = ""

    def __init__(self, reads: list[str], walks_from: list[str]) -> None:
        self.reads, self.walks_from = reads, tuple(walks_from)

    async def resolve(self, value: InsideValue, ctx: extensions.ResolveContext) -> Resolution:
        if self.reads:
            await ctx.read_rows(self.reads)
        return Resolution(walk=Walk(self.walks_from, CONTENT_RECORD_TYPES, value.depth))

    def record_ids(self, value: InsideValue) -> list[str]:
        return [value.id]

    def with_record_ids(self, value: InsideValue, ids: list[str]) -> InsideValue:
        return value.model_copy(update={"id": ids[0]})

    def summary(self, value: InsideValue, resolution: Resolution, walk: extensions.WalkSummary | None) -> None:
        return None


@pytest.mark.parametrize(("reads", "asked"), [
    ([], [["Legal", "Board", "Shared", "Finance"]]),
    (["Legal"], [["Legal"], ["Board", "Shared", "Finance"]]),
    (["Board", "Shared"], [["Board", "Shared"], ["Legal", "Finance"]]),
    (["Finance", "Shared", "Board", "Legal"], [["Finance", "Shared", "Board", "Legal"]]),
], ids=["reads none", "reads one", "reads the two it may not name", "reads all"])
async def test_a_walk_starts_only_at_roots_that_were_read_whoever_read_them(
    monkeypatch: pytest.MonkeyPatch, may_open: set[str], reads: list[str], asked: list[list[str]],
) -> None:
    may_open.discard("Board")
    drive = Drive()
    drive.rows["Shared"]["connectorId"] = "another app"
    checked: list[list[str]] = []
    admitted = access_module.admitted_node_ids

    async def noted(provider: object, context: object, keys: Any) -> frozenset[str]:  # noqa: ANN401
        checked.append(list(keys))
        return await admitted(provider, context, checked[-1])

    monkeypatch.setattr(access_module, "admitted_node_ids", noted)
    monkeypatch.setattr(edition_config, "record_query_extensions", ("x:NAMES",))
    names = _Names(reads, ["Legal", "Board", "Shared", "Finance"])
    monkeypatch.setattr(extensions, "_load", lambda path: RecordQueryExtension(conditions=(names,)))
    extensions.registry.cache_clear()
    query = RecordQuery.model_validate({"where": [{"names": {"id": "Legal", "depth": 1}}], "limit": 50})
    ids, _, _ = await found(query, drive)
    assert drive.walks[0]["ids"] == ["Legal", "Finance"]
    assert ids == {"Legal/MSA.pdf", "Legal/2026", "Legal/Handbook", "Shared/Q3 plan.xlsx"}
    assert checked[:len(asked)] == asked and not any("Board" in keys for keys in checked[len(asked):])


class _Pages:
    """A condition for the hook's ``count_where``: what lies inside a folder, with
    its line naming how many of the matched records are pages."""

    name = "with_pages"
    model = InsideValue
    description = '{"with_pages": {"id": folder}}'

    async def resolve(self, value: InsideValue, ctx: extensions.ResolveContext) -> Resolution:
        return Resolution(walk=Walk((value.id,), CONTENT_RECORD_TYPES, value.depth),
                          count_where=FieldCondition.model_validate({"field": "record_type",
                                                                     "in": ["CONFLUENCE_PAGE"]}))

    def record_ids(self, value: InsideValue) -> list[str]:
        return [value.id]

    def with_record_ids(self, value: InsideValue, ids: list[str]) -> InsideValue:
        return value.model_copy(update={"id": ids[0]})

    def summary(self, value: InsideValue, resolution: Resolution, walk: extensions.WalkSummary | None) -> str:
        return f"{resolution.counted} pages"


async def test_count_where_counts_the_matched_records_it_names_and_hands_the_count_to_the_line(
    monkeypatch: pytest.MonkeyPatch, may_open: set[str],
) -> None:
    monkeypatch.setattr(edition_config, "record_query_extensions", ("x:PAGES",))
    monkeypatch.setattr(extensions, "_load", lambda path: RecordQueryExtension(conditions=(_Pages(),)))
    extensions.registry.cache_clear()
    query = RecordQuery.model_validate({"where": [{"with_pages": {"id": "Legal"}}], "limit": 50})
    result = await run_record_query(Drive(), VIEWER, query)
    assert result.notes == ["2 pages"]
    # Only matched records count: a page the viewer cannot open, or one another condition drops, is not counted.
    may_open.discard("Legal/Handbook/Signing")
    files = RecordQuery.model_validate({"where": [{"with_pages": {"id": "Legal"}},
                                                  {"field": "record_type", "in": ["FILE"]}], "limit": 50})
    assert (await run_record_query(Drive(), VIEWER, query)).notes == ["1 pages"]
    assert (await run_record_query(Drive(), VIEWER, files)).notes == ["0 pages"]


def test_without_count_where_nothing_is_counted() -> None:
    assert Resolution().count_where is None and Resolution().counted is None


class _WideningDrive(Drive):
    """Two scans of one query: the first, capped, reaches the NDA only through a folder the viewer cannot open; the
    wider second also reaches it through one they can."""

    NDA, HIDDEN, OPEN = "Legal/2026/NDA Acme.pdf", "Legal/2026", "Legal/Handbook"

    def __init__(self) -> None:
        super().__init__()
        self.scans = 0

    async def get_record_query_candidates(self, org_id: str, **kw: Any) -> RecordCandidates:  # noqa: ANN401
        self.scans += 1
        edges = [WalkEdge(self.HIDDEN, "Legal", "drive"), WalkEdge(self.NDA, self.HIDDEN, "drive")]
        keys = [self.NDA, self.HIDDEN]
        if self.scans > 1:
            edges += [WalkEdge(self.OPEN, "Legal", "drive"), WalkEdge(self.NDA, self.OPEN, "drive")]
            keys.append(self.OPEN)
        return RecordCandidates([CandidateKey(k, self.rows[k]["updatedAt"]) for k in keys],
                                capped=self.scans == 1, walk=tuple(edges), walk_capped=self.scans == 1)


async def test_a_record_a_narrower_walk_did_not_reach_is_admitted_when_a_wider_one_does(may_open: set[str]) -> None:
    may_open.discard(_WideningDrive.HIDDEN)
    drive = _WideningDrive()

    result = await run_record_query(drive, VIEWER, inside("Legal"), scan_cap=2)

    assert drive.scans == 2
    assert {r["record_id"] for r in result.rows} == {_WideningDrive.NDA, _WideningDrive.OPEN}
