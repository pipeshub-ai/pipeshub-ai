"""Every write that puts a record in QUEUED or NOT_STARTED sets ``queuedAtTimestamp``, the clock the stranded sweep ages a waiting record from.

A waiting row with no finite clock cannot be found by an index on the clock, so the recovery pass has to read it through a legacy walk for as long as
one can exist. This test lists, by syntax, every dict literal in ``app/`` that sets ``indexingStatus`` to one of the two statuses, and every assignment
``x["indexingStatus"] = <QUEUED|NOT_STARTED>``, and fails on a writer that neither sets the clock beside it nor is listed below with its reason. The
listing is asserted equal to what is found, so a writer that is removed or moved is a test failure too, not a stale entry. Writers that go through a
provider's own statements (``compare_and_set_indexing_status`` and the swap helpers) stamp in the provider and are covered by the provider tests.
"""
from __future__ import annotations

import ast
from pathlib import Path

from tests.support.edition_defaults import waiting_status_writers_extra

APP = Path(__file__).resolve().parents[2] / "app"
WAITING = ("QUEUED", "NOT_STARTED")
CLOCK = "queuedAtTimestamp"

# (file, function) -> why no clock is set in that dict. A dict with a ``**spread`` is judged by the spread's own name below.
NOT_STAMPED = {
    ("services/messaging/kafka/handlers/record.py", "_note_outage_wait"): "a conditional note on a record that is already QUEUED: it sets queuedAtTimestamp beside the reason in the same write (the status is only the match condition)",
    ("services/messaging/kafka/handlers/record.py", "_trigger_next_queued_duplicate"): "a filter of the search for the other waiting copies, not a write",
    ("connectors/sources/github_teams/git_sync.py", "_count_pending"): "a filter of a count of the waiting records, not a write",
    ("connectors/sources/gitlab/repos.py", "_note_owed_calls"): "a filter of a count of the waiting records, not a write",
    ("modules/transformers/sink_orchestrator.py", "sink_only_end_fields"): "a sink-only record's end state: it is never queued for indexing and the sweep does not walk it",
    ("services/chat_attachments/uploads.py", "attachment_record_doc"): "a chat attachment's record: an upload the sweep never republishes (not eligible), created in place",
    ("connectors/api/router.py", "_record_as_of"): "a reply that describes an earlier version of an artifact, not a write",
    ("connectors/services/vector_store_rebuild.py", "_park_unsent"): "the expectation of a write that parks the record again (AUTO_INDEX_OFF), not a write of QUEUED",
    ("services/messaging/kafka/handlers/record.py", "_switch_off_again"): "the expectation of a write that turns the record off again (AUTO_INDEX_OFF), not a write of QUEUED",
    **waiting_status_writers_extra()[0],
}
# The dict writers that set the clock beside the status (or through the QUEUE kind), listed so a new one is seen by whoever adds it.
STAMPED = {
    ("connectors/services/vector_store_rebuild.py", "_claim_parked"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "_process_record_body"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "drop_indexed_copies"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "_reset_indexing_status_to_queued"),
    ("events/events.py", "write"),                    # the cut writer's inner write
    ("events/events.py", "_check_duplicate_by_md5"),
    ("indexing_main.py", "process_single_record"),    # the recovery restore
    ("services/messaging/kafka/handlers/record.py", "requeue_updates"),
    ("modules/indexing/rate_limit_deferral.py", "deferral_updates"),
    ("services/messaging/kafka/handlers/entity.py", "_requeued_fields"),
    *waiting_status_writers_extra()[1],
}


def _names_waiting(node: ast.AST) -> bool:
    text = ast.unparse(node)
    return any(status in text for status in WAITING)


def _writers_in(rel: str, source: str) -> dict[tuple[str, str], bool]:
    """{(file, function): every waiting-status write of the function also sets the clock}, from one file's source.

    A function with several writes is stamped only if each is: one write without the clock fails it whatever the others do. A dict
    literal is stamped by its own ``queuedAtTimestamp`` key; an assignment ``x["indexingStatus"] = <waiting>`` into a dict a caller builds
    is stamped by an assignment ``x["queuedAtTimestamp"] = ...`` to the SAME name in the same function (a clock in another dict, or
    only named in a string, does not count)."""
    found: dict[tuple[str, str], bool] = {}
    if "indexingStatus" not in source:
        return found
    tree = ast.parse(source)
    functions = [fn for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)]
    owner: dict[int, ast.AST] = {}
    for fn in functions:
        for node in ast.walk(fn):
            owner[id(node)] = fn

    def record(node: ast.AST, stamped: bool) -> None:
        fn = owner.get(id(node))
        key = (rel, getattr(fn, "name", "<module>"))
        found[key] = found.get(key, True) and stamped

    def assigns_clock_to(fn: ast.AST | None, name: str) -> bool:
        return any(
            isinstance(node, ast.Assign) and any(_is_subscript_of(t, name, CLOCK) for t in node.targets)
            for node in ast.walk(fn if fn is not None else tree)
        )

    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value == "indexingStatus" and _names_waiting(value):
                    record(node, CLOCK in {k.value for k in node.keys if isinstance(k, ast.Constant)})
        elif isinstance(node, ast.Assign) and _names_waiting(node.value):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) and target.slice.value == "indexingStatus":
                    holder = ast.unparse(target.value)
                    record(node, assigns_clock_to(owner.get(id(node)), holder))
    return found


def _is_subscript_of(target: ast.AST, name: str, key: str) -> bool:
    return (
        isinstance(target, ast.Subscript) and ast.unparse(target.value) == name
        and isinstance(target.slice, ast.Constant) and target.slice.value == key
    )


def _writers() -> dict[tuple[str, str], bool]:
    """{(file, function): the function's waiting-status writes all set the clock} for every file under ``app/``."""
    found: dict[tuple[str, str], bool] = {}
    for path in sorted(APP.rglob("*.py")):
        found.update(_writers_in(str(path.relative_to(APP)), path.read_text()))
    return found


def test_every_writer_of_a_waiting_status_sets_the_clock_or_is_listed_with_its_reason() -> None:
    found = _writers()
    unstamped = {key for key, stamped in found.items() if not stamped}
    assert unstamped == set(NOT_STAMPED), (
        f"a writer of QUEUED/NOT_STARTED without queuedAtTimestamp (set it beside the status, or list it in NOT_STAMPED with why): "
        f"{sorted(unstamped - set(NOT_STAMPED))}; listed but now stamped or gone: {sorted(set(NOT_STAMPED) - unstamped)}"
    )
    stamped = {key for key, ok in found.items() if ok}
    assert stamped == STAMPED, f"the list of stamped writers differs: new {sorted(stamped - STAMPED)}, gone {sorted(STAMPED - stamped)}"


def _stamped(source: str) -> dict[str, bool]:
    return {fn: ok for (_, fn), ok in _writers_in("x.py", source).items()}


def test_the_check_sees_a_writer_that_forgets_the_clock() -> None:
    """The scan itself, on the code it reads: a dict that sets a waiting status and no clock is found unstamped."""
    assert _stamped('def f():\n    return {"indexingStatus": ProgressStatus.QUEUED.value}\n') == {"f": False}
    assert _stamped('def g():\n    return {"indexingStatus": "NOT_STARTED", "queuedAtTimestamp": 1}\n') == {"g": True}


def test_one_unstamped_write_fails_a_function_whatever_its_other_writes_do() -> None:
    both = (
        'def f():\n'
        '    first = {"indexingStatus": "QUEUED"}\n'
        '    second = {"indexingStatus": "QUEUED", "queuedAtTimestamp": 1}\n'
        '    return first, second\n'
    )
    assert _stamped(both) == {"f": False}
    assert _stamped(both.replace("first = {", "first = {'queuedAtTimestamp': 0, ")) == {"f": True}


def test_an_assignment_is_stamped_only_by_a_clock_assigned_to_the_same_dict() -> None:
    same = 'def f(updates):\n    updates["indexingStatus"] = "QUEUED"\n    updates["queuedAtTimestamp"] = 1\n'
    assert _stamped(same) == {"f": True}
    other_dict = 'def f(updates):\n    updates["indexingStatus"] = "QUEUED"\n    return {"queuedAtTimestamp": 1}\n'
    assert _stamped(other_dict) == {"f": False}
    other_name = 'def f(updates, extra):\n    updates["indexingStatus"] = "QUEUED"\n    extra["queuedAtTimestamp"] = 1\n'
    assert _stamped(other_name) == {"f": False}
    only_text = 'def f(updates):\n    updates["indexingStatus"] = "QUEUED"\n    log("queuedAtTimestamp")\n'
    assert _stamped(only_text) == {"f": False}
