"""A key applies only to the records in the scope it names (``app/modules/retrieval/attribute_key_scope.py``): a Notion key to the
rows of its own data source, a Salesforce key to the records of its object. A record of the key's connector outside that
scope is in neither ``missing`` nor ``missing: false``, is not unknown and is not counted as empty. So is a record of a
type its connector writes no values on (``KEY_RECORD_TYPES``): a Jira attachment or comment holds no Jira key, while a
Jira ticket is judged as before (``docs/record-query.md``)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
from app.modules.retrieval.attribute_key_scope import (
    GROUP_ROW_KEY,
    KEY_RECORD_TYPES,
    KEYS_CONNECTOR_WIDE,
    KEYS_FOR_EVERY_RECORD,
    KEYS_SCOPED_BY_GROUP,
    KEYS_SCOPED_BY_OBJECT,
    KEYS_SCOPED_BY_PARENT,
    KEYS_SCOPED_BY_REPOSITORY,
    in_key_scope,
)

from app.config.constants.arangodb import Connectors
from app.connectors.sources.notion.property_attributes import attribute_kit_for
from app.models.entities import RecordType
from app.modules.attributes.claims import encode_map
from app.modules.attributes.definition import AttributeDefinition, AttributeType
from app.modules.retrieval.record_query import attributes as attr
from app.modules.retrieval.record_query.evaluate import (
    NO_VALUE,
    NOT_KEPT,
    VALUE_UNKNOWN,
    aggregate_value,
    tally,
    unassigned,
    without_group,
)
from app.modules.retrieval.record_query.model import RecordQuery
from tests.unit.connectors.attributes import notion_world as world

APP = "notion-app"
KIT = attribute_kit_for(APP, Connectors.NOTION.value)
FOUND = KIT.definitions(world.DEFINITIONS)
DEFS = {d.key: d for d in FOUND.definitions}
TASKS_STAGE = f"{APP}/{world.ref(world.DS_TASKS, 'St%3Ag')}"
DEALS_STAGE = f"{APP}/{world.ref(world.DS_DEALS, 'St%3Ag')}"
SOURCES = Path(__file__).resolve().parents[4] / "app" / "connectors" / "sources"


def _notion_rows() -> dict[str, dict[str, Any]]:
    """The world's rows as the record query reads them: shipped (Stage Build), retired, empty (no Stage), deal (the
    Deals data source) and page (no row of any data source)."""
    names = ("shipped", "retired", "empty", "deal", "page")
    out = {}
    for name, page in zip(names, world.ROWS, strict=True):
        parent = page.get("parent") or {}
        out[name] = {
            "_key": name, "recordName": name, "recordType": "WEBPAGE", "connectorName": Connectors.NOTION.value,
            "connectorId": APP, "externalParentId": parent.get("data_source_id") or parent.get("page_id"),
            "sourceAttributes": encode_map(KIT.values(page, FOUND.fetched)),
            "people": [], "organizations": [], "links": [],
        }
    return out


def _ask(where: list[dict[str, Any]], rows: list[dict[str, Any]], defs: dict[str, AttributeDefinition],
         *, answered: bool = True) -> tuple[set[str], dict[str, int]]:
    binding = attr.AttributeBinding(defs, frozenset(defs) if answered else frozenset())
    resolved = [attr.resolve_row(dict(r), binding) for r in rows]
    found = tally(RecordQuery.model_validate({"where": where}), resolved)
    return {r["_key"] for r in found.matched}, dict(found.unknown)


# -- Notion: two data sources


def test_a_notion_key_is_missing_only_on_its_own_data_sources_rows() -> None:
    rows = list(_notion_rows().values())
    # "empty" has no Stage; "deal" is a row of Deals, whose Stage is another key; "page" is no row at all.
    assert _ask([{"field": TASKS_STAGE, "missing": True}], rows, DEFS) == ({"empty"}, {})
    assert _ask([{"field": TASKS_STAGE, "missing": False}], rows, DEFS) == ({"shipped", "retired"}, {})
    assert _ask([{"field": DEALS_STAGE, "missing": True}], rows, DEFS) == (set(), {})
    assert _ask([{"field": DEALS_STAGE, "missing": False}], rows, DEFS) == ({"deal"}, {})


@pytest.mark.parametrize("where", [
    [{"not": {"field": TASKS_STAGE, "missing": True}}],
    [{"not": {"field": TASKS_STAGE, "missing": False}}],
    [{"not": {"field": TASKS_STAGE, "in": ["Build"]}}],
    [{"any_of": [{"not": {"field": TASKS_STAGE, "missing": True}}, {"field": DEALS_STAGE, "in": ["nothing"]}]}],
])
def test_a_row_outside_the_key_is_in_no_negation_of_a_condition_on_it(where: list[dict[str, Any]]) -> None:
    """The Deals row and the page are outside the Tasks Stage: a negated condition on it leaves them out as the plain one
    does, and neither is unknown."""
    matched, unknown = _ask(where, list(_notion_rows().values()), DEFS)
    assert not matched & {"deal", "page"}
    assert unknown == {}


def test_a_negated_any_of_over_two_data_sources_keys_matches_the_rows_neither_branch_holds_for() -> None:
    """Neither Build in Tasks nor without a Stage in Deals: a Tasks row is judged by the Tasks branch and a Deals row by
    the Deals branch, the branch whose key does not apply to it being no match. The page, outside both keys, stays out."""
    # The evaluator reads stored option ids; binding the query maps a label to its ids first (``attributes.options_of``).
    where = [{"not": {"any_of": [{"field": TASKS_STAGE, "in": ["o-build"]}, {"field": DEALS_STAGE, "missing": True}]}}]
    assert _ask(where, list(_notion_rows().values()), DEFS) == ({"retired", "empty", "deal"}, {})
    plain = [{"any_of": [{"field": TASKS_STAGE, "in": ["o-build"]}, {"field": DEALS_STAGE, "missing": False}]}]
    assert _ask(plain, list(_notion_rows().values()), DEFS) == ({"shipped", "deal"}, {})


@pytest.mark.parametrize("negated", [False, True])
def test_an_any_of_branch_outside_its_key_is_no_branch_of_a_tasks_row(negated: bool) -> None:
    """On a Tasks row the Deals branch is not a branch at all: the any_of counts and names what the Tasks branch alone
    does, lacking the key unnegated and matched on its missing value negated."""
    binding = attr.AttributeBinding(DEFS, frozenset(DEFS))
    tasks = [attr.resolve_row(dict(r), binding) for k, r in _notion_rows().items() if k not in ("deal", "page")]

    def told(cond: dict[str, Any]) -> tuple[set[str], dict[str, int], dict[str, int]]:
        found = tally(RecordQuery.model_validate({"where": [{"not": cond} if negated else cond]}), tasks)
        return {r["_key"] for r in found.matched}, dict(found.lacking), dict(found.included)

    alone = {"field": TASKS_STAGE, "in": ["o-build"]}
    assert told({"any_of": [alone, {"field": DEALS_STAGE, "missing": False}]}) == told(alone)


TASKS_ESTIMATE = f"{APP}/{world.ref(world.DS_TASKS, 'es')}"


def test_grouped_or_summed_by_a_tasks_key_the_deals_row_and_the_page_are_not_counted_as_empty() -> None:
    binding = attr.AttributeBinding(DEFS, frozenset(DEFS))
    rows = {k: attr.resolve_row(dict(r), binding) for k, r in _notion_rows().items()}
    outside = [rows["deal"], rows["page"]]
    tasks = [r for k, r in rows.items() if k not in ("deal", "page")]
    summed = RecordQuery.model_validate({"aggregate": {"op": "sum", "field": TASKS_ESTIMATE}})
    assert aggregate_value(summed, list(rows.values())) == aggregate_value(summed, tasks)
    assert aggregate_value(summed, outside) == (None, 0, 0)
    grouped = RecordQuery.model_validate({"group_by": {"field": TASKS_STAGE}})
    apart = {g.key: (g.label, g.count) for g in unassigned(grouped, list(rows.values()))}
    assert apart == {NO_VALUE: (f"(no {TASKS_STAGE})", 1), NOT_KEPT: (f"({TASKS_STAGE} does not apply)", 2)}


def test_a_row_of_another_data_source_is_not_unknown_while_the_key_is_read() -> None:
    rows = list(_notion_rows().values())
    # Every Tasks row may hold the key while its values are still being read; the Deals row and the page cannot.
    assert _ask([{"field": TASKS_STAGE, "missing": True}], rows, DEFS, answered=False) == (set(), {TASKS_STAGE: 3})


def test_a_row_outside_the_key_neither_holds_nor_lacks_it() -> None:
    binding = attr.AttributeBinding(DEFS, frozenset(DEFS))
    deal = attr.resolve_row(_notion_rows()["deal"], binding)
    assert not attr.applies(deal, TASKS_STAGE)
    assert TASKS_STAGE not in deal[attr.ABSENT] and TASKS_STAGE not in deal[attr.UNKNOWN]
    assert attr.applies(deal, DEALS_STAGE)


def test_a_notion_row_without_its_parent_in_the_row_is_outside_every_key() -> None:
    row = {**_notion_rows()["empty"], "externalParentId": None}
    assert _ask([{"field": TASKS_STAGE, "missing": True}], [row], DEFS) == (set(), {})


# -- keys that name no narrower scope


def _jira(i: int, values: dict[str, Any] | None, *, record_type: str = "TICKET") -> dict[str, Any]:
    return {"_key": f"j{i}", "recordName": f"j{i}", "recordType": record_type, "connectorName": "JIRA",
            "connectorId": "jira-app", "externalParentId": f"parent-{i}",
            "sourceAttributes": json.dumps(values) if values else None, "people": [], "organizations": [], "links": []}


JIRA_KEY = "jira-app/customfield_10001"
JIRA_DEF = AttributeDefinition(key=JIRA_KEY, label="Team", type=AttributeType.KEYWORD, connector_name="JIRA",
                               connector_id="jira-app")


def test_a_jira_key_is_missing_on_every_ticket_of_its_connector_as_before() -> None:
    rows = [_jira(1, {JIRA_KEY: "Web"}), _jira(2, None), _jira(3, None)]
    assert _ask([{"field": JIRA_KEY, "missing": True}], rows, {JIRA_KEY: JIRA_DEF}) == ({"j2", "j3"}, {})
    assert _ask([{"field": JIRA_KEY, "missing": False}], rows, {JIRA_KEY: JIRA_DEF}) == ({"j1"}, {})
    assert in_key_scope("JIRA", JIRA_KEY, {"recordType": "TICKET"})
    assert not in_key_scope("JIRA", JIRA_KEY, {"recordType": "FILE"})


def test_an_any_of_branch_whose_all_of_needs_another_connectors_key_is_no_branch() -> None:
    """A Zendesk ticket whose due date is not known: the first branch needs a Jira key, which cannot hold on it, so the
    branch is no branch of the ticket's and its due date is not asked; the second branch is a plain miss."""
    ticket = {"_key": "z1", "recordName": "z1", "recordType": "TICKET", "connectorName": "ZENDESK",
              "connectorId": "zendesk-app", "ticket": {"status": "OPEN", "priority": "HIGH", "dueAt": None},
              "people": [], "organizations": [], "links": []}
    where = [{"any_of": [{"all_of": [{"field": JIRA_KEY, "in": ["Web"]}, {"field": "due", "from": "2026-01-01"}]},
                         {"field": "priority", "in": ["LOW"]}]}]
    assert _ask(where, [ticket], {JIRA_KEY: JIRA_DEF}) == (set(), {})


def _jira_world() -> list[dict[str, Any]]:
    """A ticket with the key, one without, and an attachment and a comment of the same site, which Jira stores no field
    values on."""
    return [_jira(1, {JIRA_KEY: "Web"}), _jira(2, None), _jira(3, None, record_type="FILE"),
            _jira(4, None, record_type="COMMENT")]


@pytest.mark.parametrize("answered", [True, False])
def test_a_jira_file_or_comment_is_in_neither_missing_nor_its_negation(answered: bool) -> None:
    rows = _jira_world()
    defs = {JIRA_KEY: JIRA_DEF}
    if answered:
        assert _ask([{"field": JIRA_KEY, "missing": True}], rows, defs) == ({"j2"}, {})
        assert _ask([{"field": JIRA_KEY, "missing": False}], rows, defs) == ({"j1"}, {})
    else:
        # While the key's values are read, only the tickets are unknown.
        assert _ask([{"field": JIRA_KEY, "missing": True}], rows, defs, answered=False) == (set(), {JIRA_KEY: 2})
    for name in ("j3", "j4"):
        resolved = attr.resolve_row(dict(next(r for r in rows if r["_key"] == name)),
                                    attr.AttributeBinding(defs, frozenset(defs) if answered else frozenset()))
        assert not attr.applies(resolved, JIRA_KEY)


def test_a_jira_file_or_comment_is_not_counted_as_lacking_the_key() -> None:
    rows = _jira_world()
    binding = attr.AttributeBinding({JIRA_KEY: JIRA_DEF}, frozenset({JIRA_KEY}))
    found = tally(RecordQuery.model_validate({"where": [{"field": JIRA_KEY, "in": ["Web"]}]}),
                  [attr.resolve_row(dict(r), binding) for r in rows])
    assert {r["_key"] for r in found.matched} == {"j1"}
    # Only the ticket without a value lacks it; the attachment and the comment are counted as outside the key.
    assert dict(found.lacking) == {JIRA_KEY: 1}
    assert dict(found.never_carried) == {JIRA_KEY: 2}
    assert not found.unknown


def test_grouped_by_a_jira_key_a_file_or_comment_is_apart_from_those_without_a_value() -> None:
    rows = _jira_world()
    binding = attr.AttributeBinding({JIRA_KEY: JIRA_DEF}, frozenset({JIRA_KEY}))
    resolved = [attr.resolve_row(dict(r), binding) for r in rows]
    query = RecordQuery.model_validate({"group_by": {"field": JIRA_KEY}})
    by_why = {why: sorted(r["_key"] for r in lacking) for why, lacking in without_group(query, resolved).items()}
    assert by_why == {NO_VALUE: ["j2"], NOT_KEPT: ["j3", "j4"]}
    labels = {g.key: (g.label, g.count) for g in unassigned(query, resolved)}
    assert labels == {NO_VALUE: (f"(no {JIRA_KEY})", 1), NOT_KEPT: (f"({JIRA_KEY} does not apply)", 2)}
    unread = attr.AttributeBinding({JIRA_KEY: JIRA_DEF}, frozenset())
    by_why = {why: sorted(r["_key"] for r in lacking) for why, lacking in
              without_group(query, [attr.resolve_row(dict(r), unread) for r in rows]).items()}
    assert by_why == {VALUE_UNKNOWN: ["j1", "j2"], NOT_KEPT: ["j3", "j4"]}


POINTS_KEY = "jira-app/customfield_10016"
POINTS_DEF = AttributeDefinition(key=POINTS_KEY, label="Points", type=AttributeType.NUMBER, connector_name="JIRA",
                                 connector_id="jira-app")


def test_an_aggregate_of_a_jira_key_neither_sums_nor_misses_a_file_or_comment() -> None:
    rows = [_jira(1, {POINTS_KEY: 3}), _jira(2, None), _jira(3, None, record_type="FILE"),
            _jira(4, None, record_type="COMMENT")]
    binding = attr.AttributeBinding({POINTS_KEY: POINTS_DEF}, frozenset({POINTS_KEY}))
    resolved = [attr.resolve_row(dict(r), binding) for r in rows]
    query = RecordQuery.model_validate({"aggregate": {"op": "sum", "field": POINTS_KEY}})
    assert aggregate_value(query, resolved) == (3.0, 1, 0)
    unread = attr.AttributeBinding({POINTS_KEY: POINTS_DEF}, frozenset())
    assert aggregate_value(query, [attr.resolve_row(dict(r), unread) for r in rows]) == (None, 0, 2)
    # Grouped, the bucket of records outside the key sums nothing and lacks nothing.
    outside = [r for r in resolved if r["_key"] in ("j3", "j4")]
    assert aggregate_value(query, outside) == (None, 0, 0)


# -- GitHub: one repository's labels


GH_APP = "gh-app"


def _issue(name: str, repo: str | None, values: dict[str, Any] | None) -> dict[str, Any]:
    return {"_key": name, "recordName": name, "recordType": "TICKET", "connectorName": "GITHUB", "connectorId": GH_APP,
            GROUP_ROW_KEY: f"{repo}-work-items" if repo else None,
            "sourceAttributes": json.dumps(values) if values else None, "people": [], "organizations": [], "links": []}


def test_a_github_label_key_applies_only_to_the_issues_of_its_repository() -> None:
    from app.connectors.sources.github.issue_labels import (
        attribute_kit_for as github_kit,
    )

    kit = github_kit(GH_APP, Connectors.GITHUB.value)
    found = kit.definitions([{"repository_id": "101", "full_name": "acme/web", "labels": [{"id": 7, "name": "bug"}]},
                             {"repository_id": "202", "full_name": "acme/api", "labels": []}])
    defs = {d.key: d for d in found.definitions}
    (web,) = [k for k, d in defs.items() if d.label == "Labels (acme/web)"]
    rows = [_issue("web-bug", "101", {web: ["7"]}), _issue("web-none", "101", None), _issue("api-1", "202", None),
            _issue("api-2", "202", None), _issue("nowhere", None, None)]
    assert _ask([{"field": web, "missing": True}], rows, defs) == ({"web-none"}, {})
    assert _ask([{"field": web, "missing": False}], rows, defs) == ({"web-bug"}, {})
    # While the key is read, only its repository's issues are unknown.
    assert _ask([{"field": web, "missing": True}], rows, defs, answered=False) == (set(), {web: 2})
    query = RecordQuery.model_validate({"group_by": {"field": web}})
    binding = attr.AttributeBinding(defs, frozenset(defs))
    by_why = {why: sorted(r["_key"] for r in lacking)
              for why, lacking in without_group(query, [attr.resolve_row(dict(r), binding) for r in rows]).items()}
    assert by_why == {NO_VALUE: ["web-none"], NOT_KEPT: ["api-1", "api-2", "nowhere"]}
    assert in_key_scope("GITHUB", web, {"recordType": "TICKET", GROUP_ROW_KEY: "101-work-items"})
    assert not in_key_scope("GITHUB", web, {"recordType": "TICKET", GROUP_ROW_KEY: "1010-work-items"})


def test_the_repository_groups_are_the_ones_github_files_records_in() -> None:
    from app.connectors.sources.github.issue_labels import KIND
    from app.connectors.sources.github_teams.repo_scope import REPO_CHILD_GROUP_SUFFIXES
    from app.modules.retrieval import attribute_key_scope

    assert attribute_key_scope._REPOSITORY_GROUP_SUFFIXES == REPO_CHILD_GROUP_SUFFIXES
    assert attribute_key_scope._REPOSITORY_KEY_KIND == KIND


# -- SharePoint: one library's column


def test_a_sharepoint_column_key_applies_only_to_the_files_of_its_library() -> None:
    from app.connectors.sources.microsoft.common.column_attributes import (
        attribute_kit_for as sharepoint_kit,
    )

    from tests.unit.connectors.attributes import sharepoint_world as sp

    kit = sharepoint_kit("sp-app", Connectors.SHAREPOINT_ONLINE.value)
    found = kit.definitions(sp.DEFINITIONS)
    defs = {d.key: d for d in found.definitions}
    status = f"sp-app/{sp.ref(sp.LIB_CONTRACTS, 'Status')}"
    invoice_status = f"sp-app/{sp.ref(sp.LIB_INVOICES, 'Status')}"
    assert {status, invoice_status} <= set(defs), "one column name in two libraries is two keys"

    def row(name: str, drive: str | None, payload: dict[str, Any] | None, record_type: str = "FILE") -> dict[str, Any]:
        values = kit.values(payload, found.fetched) if payload else None
        return {"_key": name, "recordName": name, "recordType": record_type,
                "connectorName": Connectors.SHAREPOINT_ONLINE.value, "connectorId": "sp-app", GROUP_ROW_KEY: drive,
                "sourceAttributes": encode_map(values) if values else None, "people": [], "organizations": [],
                "links": []}

    rows = [row("signed", sp.LIB_CONTRACTS, sp.RECORDS[0]), row("archived", sp.LIB_CONTRACTS, sp.RECORDS[1]),
            row("bare", sp.LIB_CONTRACTS, {"drive_id": sp.LIB_CONTRACTS, "fields": {}}),
            row("invoice", sp.LIB_INVOICES, sp.RECORDS[2]), row("page", sp.LIB_CONTRACTS, None, "SHAREPOINT_PAGE"),
            row("nowhere", None, None)]
    assert _ask([{"field": status, "missing": True}], rows, defs) == ({"bare"}, {})
    assert _ask([{"field": status, "in": ["Signed"]}], rows, defs) == ({"signed"}, {})
    assert _ask([{"field": invoice_status, "missing": False}], rows, defs) == ({"invoice"}, {})
    # While the key is read, only its library's files are unknown.
    assert _ask([{"field": status, "missing": True}], rows, defs, answered=False) == (set(), {status: 3})
    assert in_key_scope(Connectors.SHAREPOINT_ONLINE.value, status, {"recordType": "FILE", GROUP_ROW_KEY: sp.LIB_CONTRACTS})
    assert not in_key_scope(Connectors.SHAREPOINT_ONLINE.value, status,
                            {"recordType": "FILE", GROUP_ROW_KEY: sp.LIB_INVOICES})
    assert not in_key_scope(Connectors.SHAREPOINT_ONLINE.value, status,
                            {"recordType": "SHAREPOINT_LIST_ITEM", GROUP_ROW_KEY: sp.LIB_CONTRACTS})


def test_a_sharepoint_file_whose_fields_were_not_read_is_unknown_never_missing() -> None:
    from app.connectors.sources.microsoft.common.column_attributes import (
        attribute_kit_for as sharepoint_kit,
    )

    from tests.unit.connectors.attributes import sharepoint_world as sp

    kit = sharepoint_kit("sp-app", Connectors.SHAREPOINT_ONLINE.value)
    found = kit.definitions(sp.DEFINITIONS)
    defs = {d.key: d for d in found.definitions}
    paid = f"sp-app/{sp.ref(sp.LIB_INVOICES, 'Paid')}"
    unread = {"_key": "unread", "recordName": "unread", "recordType": "FILE",
              "connectorName": Connectors.SHAREPOINT_ONLINE.value, "connectorId": "sp-app",
              GROUP_ROW_KEY: sp.LIB_INVOICES, "sourceAttributes": encode_map(kit.values(sp.RECORDS[3], found.fetched)),
              "people": [], "organizations": [], "links": []}
    assert _ask([{"field": paid, "missing": True}], [unread], defs) == (set(), {paid: 1})
    assert _ask([{"field": paid, "in": ["FALSE"]}], [unread], defs)[0] == set()


# -- Salesforce: one object's field


def test_a_salesforce_key_applies_only_to_records_of_its_object() -> None:
    key = "sf-app/Case.Region__c"
    d = AttributeDefinition(key=key, label="Region", type=AttributeType.KEYWORD, connector_name="SALESFORCE",
                            connector_id="sf-app")

    def row(name: str, record_type: str, values: dict[str, Any] | None) -> dict[str, Any]:
        return {"_key": name, "recordName": name, "recordType": record_type, "connectorName": "SALESFORCE",
                "connectorId": "sf-app", "sourceAttributes": json.dumps(values) if values else None,
                "people": [], "organizations": [], "links": []}

    rows = [row("case-set", "CASE", {key: "EMEA"}), row("case-empty", "CASE", None), row("task", "TASK", None),
            row("deal", "DEAL", None)]
    assert _ask([{"field": key, "missing": True}], rows, {key: d}) == ({"case-empty"}, {})
    assert _ask([{"field": key, "missing": False}], rows, {key: d}) == ({"case-set"}, {})


# -- guards


def test_every_source_whose_field_ids_are_unique_only_per_kind_names_how_a_record_is_in_a_kind() -> None:
    """A source whose field id needs its kind (``field_ids_per_kind``) has keys narrower than its connector: the table
    must say which records are in the kind, or a record of another kind reads as missing the key."""
    per_kind = [p for p in SOURCES.rglob("*.py") if re.search(r"^\s*field_ids_per_kind = True", p.read_text(encoding="utf-8"), re.M)]
    assert sorted(str(p.relative_to(SOURCES)) for p in per_kind) == [
        "microsoft/common/column_attributes.py", "notion/property_attributes.py"]
    assert {Connectors.NOTION.value, Connectors.NOTION_PERSONAL.value} <= KEYS_SCOPED_BY_PARENT
    assert Connectors.SHAREPOINT_ONLINE.value in KEYS_SCOPED_BY_GROUP


@pytest.mark.parametrize("name", sorted({*KEYS_SCOPED_BY_PARENT, *KEYS_SCOPED_BY_OBJECT, *KEY_RECORD_TYPES,
                                         *KEYS_FOR_EVERY_RECORD, *KEYS_SCOPED_BY_REPOSITORY, *KEYS_CONNECTOR_WIDE,
                                         *KEYS_SCOPED_BY_GROUP}))
def test_every_scoped_connector_is_a_connector(name: str) -> None:
    assert name in {c.value for c in Connectors}


#: Every source folder that writes a record's ``source_attributes`` (on the record, or as a values chunk), to the
#: connector names its records carry. The Jira Cloud folder is also the personal connector's (a subclass).
SOURCE_ATTRIBUTE_WRITERS: dict[str, set[str]] = {
    "atlassian/jira_cloud": {Connectors.JIRA.value, Connectors.JIRA_PERSONAL.value, Connectors.JIRA_CLOUD_PERSONAL.value},
    "custom_source": {Connectors.CUSTOM_SOURCE.value},
    "github": {Connectors.GITHUB.value},
    "linear": {Connectors.LINEAR.value},
    "microsoft": {Connectors.SHAREPOINT_ONLINE.value},
    "notion": {Connectors.NOTION.value, Connectors.NOTION_PERSONAL.value},
    "salesforce": {Connectors.SALESFORCE.value},
    "zendesk": {Connectors.ZENDESK.value},
}
_WRITES = re.compile(r"\bsource_attributes\s*=(?!=)|\bChunkRead\(")


def test_every_connector_that_writes_source_attributes_is_in_a_scope_table() -> None:
    """A connector missing from every table would have its keys read as missing on records it never writes values on
    (a file, a comment): a new writer must say which of its records hold its keys."""
    found: set[str] = set()
    for path in SOURCES.rglob("*.py"):
        if _WRITES.search(path.read_text(encoding="utf-8")):
            parts = path.relative_to(SOURCES).parts
            found.add("/".join(parts[:2]) if parts[0] == "atlassian" else parts[0])
    assert found == set(SOURCE_ATTRIBUTE_WRITERS)
    tables = {*KEY_RECORD_TYPES, *KEYS_SCOPED_BY_PARENT, *KEYS_SCOPED_BY_OBJECT, *KEYS_FOR_EVERY_RECORD}
    for folder, names in SOURCE_ATTRIBUTE_WRITERS.items():
        assert names <= tables, f"{folder}: {sorted(names - tables)} in no scope table"


def test_every_writer_says_whether_its_keys_name_a_scope_narrower_than_the_connector() -> None:
    """Each connector that writes values is in exactly one key-grammar table: its keys name a parent, an object or a
    repository, or they are connector-wide for a stated reason. A new writer whose keys encode a scope cannot be left
    reading every other scope's records as missing."""
    grammar = [set(KEYS_SCOPED_BY_PARENT), set(KEYS_SCOPED_BY_OBJECT), set(KEYS_SCOPED_BY_REPOSITORY),
               set(KEYS_SCOPED_BY_GROUP), set(KEYS_CONNECTOR_WIDE)]
    for folder, names in SOURCE_ATTRIBUTE_WRITERS.items():
        for name in names:
            assert sum(name in table for table in grammar) == 1, f"{folder}: {name} is in {sum(name in t for t in grammar)} key-grammar tables"
    assert all(reason.strip() for reason in KEYS_CONNECTOR_WIDE.values())


@pytest.mark.parametrize(("name", "types"), sorted(KEY_RECORD_TYPES.items()))
def test_the_record_types_are_record_types(name: str, types: frozenset[RecordType]) -> None:
    assert types and all(isinstance(t, RecordType) for t in types), name


def test_the_salesforce_objects_are_the_ones_its_fields_are_read_for() -> None:
    from app.connectors.sources.salesforce.custom_fields import SOBJECTS

    assert set(KEYS_SCOPED_BY_OBJECT[Connectors.SALESFORCE.value]) == set(SOBJECTS)
