"""What ``find_records`` tells the model about tickets and projects: the
state category of each, the ones whose status maps to no state category (by raw status, never
guessed), list fields that count a record under each value, and a tool
description that names them without listing values."""

from __future__ import annotations

import pytest

from app.agent_loop_lib.tools.toolset import ToolsetBuilder
from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
from app.modules.retrieval.carried_fields import Carries, carries
from app.modules.retrieval.record_query import engine
from app.modules.retrieval.record_query.model import (
    Group,
    RecordQuery,
    RecordQueryResult,
)


def q(**kw: object) -> RecordQuery:
    return RecordQuery.model_validate(kw)


def test_a_state_category_filter_names_uncategorised_work_items_by_raw_status_and_how_to_reach_them() -> None:
    query = q(where=[{"field": "state_category", "in": ["done"]}])
    result = RecordQueryResult(total=4, unknown={"state_category": 12}, no_state_category={"Ready for triage": 7, "Parked": 2},
                               no_state_category_unjudged=9, never_carried={"state_category": 5})
    text = op.render(query, result)
    assert "No state category: 7 records with status 'Ready for triage', 2 records with status 'Parked'" in text
    assert "never guessed" in text and "source_status" in text
    # The other 3 (a comment, a deal) are not known, each said once; of 5 files we keep none.
    assert "3 with state_category unknown" in text and "12" not in text and " lack " not in text
    assert "Not matched: 5 are of a kind whose state_category we do not keep (" in text


def test_when_every_unjudged_record_is_uncategorised_no_other_line_speaks_of_them() -> None:
    query = q(where=[{"field": "state_category", "in": ["done"]}])
    result = RecordQueryResult(total=1, unknown={"state_category": 2}, no_state_category={"Parked": 2}, no_state_category_unjudged=2)
    text = op.render(query, result)
    assert "lack state_category" not in text and "state_category unknown" not in text and "of a kind" not in text


def test_no_reason_is_given_both_for_leaving_a_record_out_and_for_taking_one_in() -> None:
    query = q(where=[{"not": {"field": "labels", "in": ["x"]}}])
    ticket = {"_key": "t", "recordName": "t", "recordType": "TICKET", "connectorName": "JIRA", "ticket": {"labels": []}}
    files = [{"_key": f"f{i}", "recordName": f"f{i}", "recordType": "FILE", "connectorName": "DRIVE"} for i in range(5)]
    text = op.render(query, engine._result(query, [ticket, *files], approximate=False))
    assert "Included because a negated condition matches a record with no value: 1 with no labels: 1 TICKET." in text
    assert "Not matched: 5 are of a kind whose labels we do not keep (" in text
    assert "lack" not in text and "unknown" not in text


@pytest.mark.parametrize("field", ["labels", "component", "release", "iteration", "state_category"])
def test_a_kind_we_keep_no_such_field_for_is_never_said_to_have_none(field: str) -> None:
    """A page may have labels at its source."""
    page = {"_key": "p", "recordName": "p", "recordType": "CONFLUENCE_PAGE", "connectorName": "CONFLUENCE"}
    query = q(where=[{"field": field, "in": ["done"]}])
    text = op.render(query, engine._result(query, [page], approximate=False))
    assert (f"Not matched: 1 are of a kind whose {field} we do not keep "
            "(whether the source has any is not known here).") in text.splitlines()
    assert "has no" not in text and "lack" not in text


NOT_WRITTEN, STORED_BEFORE, NOT_READ = (
    "the record's fields are not written yet", "were stored before the field existed", "are not read for this type")


@pytest.mark.parametrize(("kind", "fields", "node", "reason"), [
    ("TICKET", ("labels", "state_category"), {}, NOT_WRITTEN),
    ("PROJECT", ("state_category",), {}, NOT_WRITTEN),
    ("PULL_REQUEST", ("state_category",), {}, NOT_WRITTEN),
    ("TICKET", ("labels", "component", "release", "iteration"), {"ticket": {"status": "OPEN"}}, STORED_BEFORE),
    ("MAIL", ("labels",), {}, NOT_READ),
    ("GROUP_MAIL", ("labels",), {}, NOT_READ),
    ("PULL_REQUEST", ("labels",), {"pullRequest": {"status": "OPEN", "labels": ["done"]}}, NOT_READ),
    ("DEAL", ("state_category",), {"deal": {"isClosed": True, "isWon": True}}, NOT_READ),
    ("COMMENT", ("state_category",), {}, NOT_READ),
    ("INLINE_COMMENT", ("state_category",), {}, NOT_READ),
    ("OTHERS", ("labels", "state_category"), {}, NOT_READ),
    (None, ("labels", "state_category"), {}, NOT_READ),
])
def test_the_line_of_a_value_not_known_gives_the_reason_that_is_true_of_the_kind(
    kind: str | None, fields: tuple[str, ...], node: dict[str, object], reason: str,
) -> None:
    row = {"_key": "r", "recordName": "r", "recordType": kind, "connectorName": "S", **node}
    for field in fields:
        assert (carries(field, row) is Carries.UNDECIDED) is (reason == NOT_READ)
        query = q(where=[{"field": field, "in": ["done"]}])
        text = op.render(query, engine._result(query, [row], approximate=False))
        [line] = [x for x in text.splitlines() if x.startswith("Not counted, because the value is not known yet (")]
        assert reason in line and f"1 with {field} unknown" in line, field


def test_a_grouping_by_a_list_field_says_a_record_counts_under_each_value() -> None:
    result = RecordQueryResult(total=3, groups=[Group(key="2.0", label="2.0", count=2),
                                                Group(key="2.1", label="2.1", count=2)],
                               unassigned=[Group(key="none", label="(no release)", count=1)])
    text = op.render(q(group_by={"field": "release"}), result)
    assert "Groups by release (top 2, exact counts, a record with several values counts under each):" in text
    assert "- (no release): 1 (exact)" in text
    assert "several values" not in op.render(q(group_by={"field": "status"}), RecordQueryResult(
        total=1, groups=[Group(key="OPEN", label="OPEN", count=1)]))


def test_a_grouping_by_state_category_lists_uncategorised_items_as_their_own_groups() -> None:
    result = RecordQueryResult(total=3, groups=[Group(key="done", label="done", count=2)],
                               unassigned=[Group(key="no_state_category:Parked", label="no state category: status 'Parked'", count=1)])
    text = op.render(q(group_by={"field": "state_category"}), result)
    assert "- no state category: status 'Parked': 1 (exact)" in text


def test_a_row_shows_and_cites_its_state_category_and_release() -> None:
    row = {"title": "Checkout", "type": "TICKET", "item_type": "FEATURE", "state_category": "done (Jira: Won't do)",
           "releases": ["2.0", "2.1"], "record_id": "r1"}
    text = op.render(q(), RecordQueryResult(total=1, rows=[row]))
    assert '"state_category":"done (Jira: Won\'t do)"' in text
    facts = op.row_facts(row)
    assert "state_category done (Jira: Won't do)" in facts and "releases 2.0, 2.1" in facts and "item_type FEATURE" in facts


def test_describe_lists_state_category_values_and_names_the_uncategorised() -> None:
    result = RecordQueryResult(total=3, described={"state_category": [Group(key="done", label="done", count=2)]},
                               no_state_category={"Parked": 1})
    text = op.render(q(describe=["state_category"], limit=0), result)
    assert "Values of state_category among the matches: done (2)" in text
    assert "No state category: 1 records with status 'Parked'" in text


def test_the_description_names_tickets_state_categories_and_project_fields_but_no_free_values() -> None:
    policy = KnowledgeGraphPolicy(mode=KnowledgeGraphMode.FULL, record_query=True)
    instance = KnowledgeGraph(state={KNOWLEDGE_GRAPH_POLICY_STATE_KEY: policy})
    built = ToolsetBuilder(instance, name="knowledgegraph", description="", path_prefix="/tools/knowledgegraph").tools
    (tool,) = [t for t in instance.tools_for_request(list(built)) if t.name == "knowledgegraph__find_records"]
    text = tool.description
    assert "an issue, ticket, task or story from a tracker or help desk" in text and "work item" not in text
    assert "not_started, in_progress, open, done, cancelled" in text
    assert "labels, component, release, iteration hold several values" in text
    assert "health" in text and "target_date" in text and "points" in text


def _row(key: str, **ticket: object) -> dict[str, object]:
    held = {"status": "OPEN", "sourceStatus": "Open", "stateCategory": "open", "labels": [], "components": [], **ticket}
    return {"_key": key, "recordName": key, "recordType": "TICKET", "connectorName": "JIRA", "ticket": held, "project": None,
            "createdAt": 1, "updatedAt": 1, "people": [], "organizations": [], "links": []}


def _said(rows: list[dict[str, object]], name: str) -> list[str]:
    query = q(group_by={"field": name}, limit=0)
    text = op.render(query, engine._result(query, rows, approximate=False, app_names={}))
    return text[text.index("Groups by"):].split("\n")


def test_the_lines_of_a_grouping_tell_a_file_apart_from_a_ticket_without_the_value() -> None:
    tickets = [_row("a", labels=["web"]), _row("b"), _row("c", stateCategory=None, status="UNKNOWN", sourceStatus="Parked")]
    files = [{**_row(k), "recordType": "FILE", "ticket": None} for k in "de"]
    several = ", a record with several values counts under each"
    # Of tickets alone the answer reads as it always did.
    assert _said(tickets, "labels") == [f"Groups by labels (top 1, exact counts{several}):", "- web: 1 (exact)", "- (no labels): 2 (exact)"]
    assert _said([*tickets, *files], "labels") == [
        f"Groups by labels (top 1, exact counts{several}):", "- web: 1 (exact)", "- (no labels): 2 (exact)",
        "- (no labels kept): 2 (exact)"]
    mail = {**files[0], "recordType": "MAIL"}
    assert _said([*tickets, *files, mail], "labels")[2:] == [
        "- (no labels): 2 (exact)", "- (no labels kept): 2 (exact)", "- unknown (labels not stored or not read): 1 (exact)"]
    by_state = ["Groups by state_category (top 1, exact counts):", "- open: 2 (exact)", "- no state category: status 'Parked': 1 (exact)"]
    assert _said(tickets, "state_category") == by_state
    assert _said([*tickets, *files], "state_category") == [*by_state, "- (no state_category kept): 2 (exact)"]


def test_the_number_of_unjudged_records_changes_no_answer() -> None:
    query = q(where=[{"field": "release", "in": ["2.0"]}])
    texts = {op.render(query, RecordQueryResult(total=1, unknown={"release": 3, "iteration": 3}, unjudged=n)) for n in (0, 3, 6)}
    assert len(texts) == 1
