"""What phase 1 of a people merge writes, as every store decides it (``graph_db/common/people_merge.py``)."""
from __future__ import annotations

from app.services.graph_db.common.people_merge import merged_key, plan_mark

KEY = "atlassian-cloud:acc-1"


def _p(source_key: str, email: str | None = None, *, other: bool = False) -> dict:
    return {"sourceKey": source_key, "email": email, "other_edges": other}


def test_folds_only_people_without_email_or_access() -> None:
    persons = {"s": _p("jira:acc-1"), "a": _p("conf:acc-1"), "e": _p("jira2:acc-1", "e@example.com"),
               "g": _p("x:acc-1", other=True)}
    plan = plan_mark("s", ["a", "e", "g", "s", "missing"], source_key=KEY, holder_id=None, persons=persons)
    assert plan is not None and (plan.marked, plan.rekey) == (["a"], True)


def test_waits_when_another_holds_the_key() -> None:
    persons = {"s": _p("jira:acc-1"), "h": _p(KEY)}
    assert plan_mark("s", [], source_key=KEY, holder_id=None, persons=persons) is None
    plan = plan_mark("s", ["h"], source_key=KEY, holder_id="h", persons=persons)
    assert plan is not None and (plan.marked, plan.rekey) == (["h"], True)
    persons["h"] = _p(KEY, other=True)
    assert plan_mark("s", ["h"], source_key=KEY, holder_id="h", persons=persons) is None


def test_nothing_to_change_writes_nothing() -> None:
    plan = plan_mark("s", [], source_key=KEY, holder_id="s", persons={"s": _p(KEY)})
    assert plan is not None and not plan.writes


def test_a_folded_survivor_or_a_folded_node_is_left_alone() -> None:
    assert plan_mark("s", ["a"], source_key=KEY, holder_id=None,
                     persons={"s": _p(merged_key("t", "s")), "a": _p("conf:acc-1")}) is None
    plan = plan_mark("s", ["a"], source_key=KEY, holder_id=None,
                     persons={"s": _p("jira:acc-1"), "a": _p(merged_key("s", "a"))})
    assert plan is not None and plan.marked == []
