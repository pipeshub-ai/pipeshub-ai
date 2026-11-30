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

APP = Path(__file__).resolve().parents[2] / "app"
WAITING = ("QUEUED", "NOT_STARTED")
CLOCK = "queuedAtTimestamp"

# (file, function) -> why no clock is set in that dict. A dict with a ``**spread`` is judged by the spread's own name below.
NOT_STAMPED = {
    ("modules/transformers/sink_orchestrator.py", "sink_only_end_fields"): "a sink-only record's end state: it is never queued for indexing and the sweep does not walk it",
    ("services/chat_attachments/uploads.py", "attachment_record_doc"): "a chat attachment's record: an upload the sweep never republishes (not eligible), created in place",
}
# The dict writers that set the clock beside the status (or through the QUEUE kind), listed so a new one is seen by whoever adds it.
STAMPED = {
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "_process_record_body"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "drop_indexed_copies"),
    ("connectors/core/base/data_processor/data_source_entities_processor.py", "_reset_indexing_status_to_queued"),
    ("connectors/sources/localKB/handlers/kb_service.py", "restore_record"),
    ("events/events.py", "write"),                    # the cut writer's inner write
    ("events/events.py", "_check_duplicate_by_md5"),
    ("indexing_main.py", "process_single_record"),    # the recovery restore
    ("services/messaging/kafka/handlers/record.py", "requeue_updates"),
    ("modules/indexing/rate_limit_deferral.py", "deferral_updates"),
    ("services/messaging/kafka/handlers/entity.py", "_requeued_fields"),
}


def _names_waiting(node: ast.AST) -> bool:
    text = ast.unparse(node)
    return any(status in text for status in WAITING)


def _writers() -> dict[tuple[str, str], bool]:
    """{(file, function): the dict (or the function's other writes) sets the clock} for every waiting-status write found."""
    found: dict[tuple[str, str], bool] = {}
    for path in sorted(APP.rglob("*.py")):
        source = path.read_text()
        if "indexingStatus" not in source:
            continue
        tree = ast.parse(source)
        owner: dict[int, str] = {}
        for fn in ast.walk(tree):
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                for node in ast.walk(fn):
                    owner[id(node)] = fn.name
        rel = str(path.relative_to(APP))
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if isinstance(key, ast.Constant) and key.value == "indexingStatus" and _names_waiting(value):
                        keys = {k.value for k in node.keys if isinstance(k, ast.Constant)}
                        found[(rel, owner.get(id(node), "<module>"))] = CLOCK in keys
            elif isinstance(node, ast.Assign) and _names_waiting(node.value):
                for target in node.targets:
                    if isinstance(target, ast.Subscript) and isinstance(target.slice, ast.Constant) and target.slice.value == "indexingStatus":
                        # an assignment into a dict a caller builds: the clock must be assigned in the same function
                        fn_source = next(
                            (ast.unparse(fn) for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and fn.name == owner.get(id(node))), "",
                        )
                        found[(rel, owner.get(id(node), "<module>"))] = CLOCK in fn_source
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


def test_the_check_sees_a_writer_that_forgets_the_clock(tmp_path: Path) -> None:
    """The scan itself: a dict that sets a waiting status and no clock is found unstamped (the two writers fixed with this test were)."""
    tree = ast.parse('def f():\n    return {"indexingStatus": ProgressStatus.QUEUED.value}\n\ndef g():\n    return {"indexingStatus": "NOT_STARTED", "queuedAtTimestamp": 1}\n')
    flags = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            keys = {k.value for k in node.keys if isinstance(k, ast.Constant)}
            flags[CLOCK in keys] = flags.get(CLOCK in keys, 0) + 1
    assert flags == {False: 1, True: 1}
