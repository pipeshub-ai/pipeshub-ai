"""What ``find_records`` tells the model about tickets and projects: the
state category of each, the ones whose status maps to no state category (by raw status, never
guessed), list fields that count a record under each value, and a tool
description that names them without listing values."""

from __future__ import annotations

from app.agent_loop_lib.tools.toolset import ToolsetBuilder
from app.agents.actions.knowledge_graph.knowledge_graph import KnowledgeGraph
from app.agents.actions.knowledge_graph.ops import record_query as op
from app.agents.agent_loop.knowledge_graph_policy import (
    KNOWLEDGE_GRAPH_POLICY_STATE_KEY,
    KnowledgeGraphMode,
    KnowledgeGraphPolicy,
)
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
                               no_state_category_unjudged=9)
    text = op.render(query, result)
    assert "No state category: 7 records with status 'Ready for triage', 2 records with status 'Parked'" in text
    assert "never guessed" in text and "source_status" in text
    # The other 3 lack a state category because they are no ticket, project or pull request.
    assert "3 lack state_category" in text and "12 lack" not in text


def test_when_every_unjudged_record_is_uncategorised_no_lack_line_is_left() -> None:
    query = q(where=[{"field": "state_category", "in": ["done"]}])
    result = RecordQueryResult(total=1, unknown={"state_category": 2}, no_state_category={"Parked": 2}, no_state_category_unjudged=2)
    assert "lack state_category" not in op.render(query, result)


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


def test_the_lines_of_a_grouping_tell_a_file_as_a_record_without_the_value() -> None:
    tickets = [_row("a", labels=["web"]), _row("b"), _row("c", stateCategory=None, status="UNKNOWN", sourceStatus="Parked")]
    files = [{**_row(k), "recordType": "FILE", "ticket": None} for k in "de"]
    several = ", a record with several values counts under each"
    # Of tickets alone the answer reads as it always did.
    assert _said(tickets, "labels") == [f"Groups by labels (top 1, exact counts{several}):", "- web: 1 (exact)", "- (no labels): 2 (exact)"]
    assert _said([*tickets, *files], "labels") == [
        f"Groups by labels (top 1, exact counts{several}):", "- web: 1 (exact)", "- (no labels): 4 (exact)"]
    by_state = ["Groups by state_category (top 1, exact counts):", "- open: 2 (exact)", "- no state category: status 'Parked': 1 (exact)"]
    assert _said(tickets, "state_category") == by_state
    assert _said([*tickets, *files], "state_category") == [*by_state, "- (no state_category): 2 (exact)"]


def test_the_number_of_unjudged_records_changes_no_answer() -> None:
    query = q(where=[{"field": "release", "in": ["2.0"]}])
    texts = {op.render(query, RecordQueryResult(total=1, unknown={"release": 3, "iteration": 3}, unjudged=n)) for n in (0, 3, 6)}
    assert len(texts) == 1
