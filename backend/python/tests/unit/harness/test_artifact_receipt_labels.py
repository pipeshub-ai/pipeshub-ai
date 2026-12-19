"""Saving an artifact answers with a receipt (the artifact's id, the name the model gave it, its version). A save that
made a new artifact shows the model nothing but what it chose, so the answer's label holds what the run read and was
shown, not an unknown source for the save: a group-chat answer that wrote a file from public context is shown to the
members, as the chat loop shows it. A save that landed on an existing artifact stays unknown: its ``deduplicated`` and
its version say whether the new bytes match what an earlier run stored. Updating or promoting an artifact, and reading
one, stay unknown."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

import pytest

from app.harness.artifact_saves import (
    ARTIFACT_SAVE_RULE,
    SAVE_NAMES,
    fresh_save,
    is_save,
    with_save_review,
)
from app.harness.labels import (
    LabelSource,
    call_provenance,
    own_work_label,
    tool_kind,
    unknown_label,
)
from app.harness.tool_provenance import connector_rule, platform_rule
from harness_core.effects.journal import _labels as outcome_labels  # pyright: ignore[reportPrivateUsage]
from harness_core.effects.types import ToolExecution
from harness_core.journal.types import JournalEvent, NewEvent
from harness_core.kernel.fold import invocation_id
from harness_core.provenance.rules import OPAQUE_RULE
from harness_core.provenance.stamp import PROVENANCE_EVENT, ProvenanceStamp
from harness_core.provenance.types import NO_CONTENT, ResultProvenance
from harness_core.security.labels import label_of

if TYPE_CHECKING:
    from pydantic import JsonValue

SAVES = ("artifacts__save_artifact", "artifacts_save_artifact")
# An update or a promote names an artifact an earlier run may have written: its name and its reads are not this run's.
OTHER_RUNS = ("artifacts__update_artifact", "artifacts__promote_artifact")
READS = (
    *OTHER_RUNS,
    "artifacts__get_artifact_content",
    "artifacts__list_artifacts",
    "artifacts__get_artifact_download_url",
    "artifacts__get_record_download_url",
)


def _tool_id(name: str) -> str:
    return f"pipeshub@artifacts/{name.split('artifacts_', 1)[1].lstrip('_')}"


def _receipt(*, version: JsonValue = 1, deduplicated: JsonValue = False, success: JsonValue = True) -> str:
    """``save_artifact``'s answer, as the port holds it (its JSON)."""
    return json.dumps({
        "success": success, "artifact_id": "a-1", "name": "colors.csv", "version": version, "visibility": "VISIBLE",
        "deduplicated": deduplicated, "message": "Saved.",
    })


FRESH = _receipt()
# The same name saved again in the conversation: a bump of an earlier run's artifact, or bytes it already stored.
BUMPED = _receipt(version=2)
MATCHED = _receipt(deduplicated=True)


def _ok(content: JsonValue) -> ToolExecution:
    return ToolExecution(status="ok", content=content)


# --- the rule and the receipt ---------------------------------------------------------------------------------------


def test_the_save_names_are_the_toolset_s() -> None:
    assert set(SAVES) == SAVE_NAMES
    assert all(is_save(name) for name in SAVES)
    assert not any(is_save(name) for name in READS)


@pytest.mark.parametrize("name", SAVES)
def test_a_save_is_declared_with_a_host_claim_that_falls_back_to_unknown(name: str) -> None:
    assert platform_rule(name, _tool_id(name)) is ARTIFACT_SAVE_RULE
    assert connector_rule(name, _tool_id(name)) is ARTIFACT_SAVE_RULE
    # A result nobody reviewed (an engine's own call, an older worker's replay) stays unknown.
    assert tool_kind(name) == "opaque"
    assert ARTIFACT_SAVE_RULE.fallback.readers == "unknown"


@pytest.mark.parametrize("name", READS)
def test_an_artifact_update_promote_or_read_stays_unknown(name: str) -> None:
    assert tool_kind(name) == "opaque"
    assert platform_rule(name, _tool_id(name)) == OPAQUE_RULE


@pytest.mark.parametrize(
    ("content", "fresh"),
    [
        (FRESH, True),
        (json.loads(FRESH), True),
        (BUMPED, False),
        (MATCHED, False),
        (_receipt(version=True), False),
        (_receipt(version="1"), False),
        (_receipt(deduplicated=None), False),
        (_receipt(success=False), False),
        (json.dumps({"success": False, "error": "Failed to save artifact"}), False),
        ("Saved.", False),
        ([{"type": "text", "text": FRESH}], False),
    ],
)
def test_only_a_receipt_of_a_new_artifact_is_fresh(content: JsonValue, fresh: bool) -> None:
    assert fresh_save(content) is fresh


# --- the run's review -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", SAVES)
async def test_the_review_claims_no_content_only_for_a_new_artifact(name: str) -> None:
    review = with_save_review(None)
    assert (await review(name, _ok(FRESH))).provenance == NO_CONTENT
    assert (await review(name, _ok(BUMPED))).provenance is None
    assert (await review(name, _ok(MATCHED))).provenance is None
    assert (await review(name, ToolExecution(status="error", content=FRESH))).provenance is None


async def test_the_review_leaves_other_tools_and_an_earlier_claim_alone_and_runs_the_page_review() -> None:
    seen: list[str] = []
    org_only = ResultProvenance("unknown", "external", ())

    async def page(name: str, execution: ToolExecution) -> ToolExecution:
        seen.append(name)
        return execution

    review = with_save_review(page)
    assert (await review("artifacts__update_artifact", _ok(FRESH))).provenance is None
    assert (await review("jira__get_issue", _ok(FRESH))).provenance is None
    claimed = ToolExecution(status="ok", content=FRESH, provenance=org_only)
    assert (await review("artifacts__save_artifact", claimed)).provenance == org_only
    assert seen == ["artifacts__update_artifact", "jira__get_issue", "artifacts__save_artifact"]


async def test_the_stamp_records_a_new_artifact_as_no_content_and_a_bump_as_unknown() -> None:
    name = "artifacts__save_artifact"
    stamp = ProvenanceStamp({name: ARTIFACT_SAVE_RULE}, journal=True, sources_of=call_provenance, review=with_save_review(None))
    fresh = stamp.stamp(name, _tool_id(name), "inv-1", await stamp.reviewed(name, _ok(FRESH)))
    record = next(e for e in fresh.events if e.type == PROVENANCE_EVENT)
    assert record.data["rule"] == "artifact_save"
    assert record.data["provenance"]["readers"] == "public"  # type: ignore[index]
    bumped = await stamp.reviewed(name, _ok(BUMPED))
    assert stamp.provenance(name, bumped).readers == "unknown"
    # What the call put in the citation state is still joined in.
    cited = NewEvent("x.pipeshub.citations.recorded", {"records": {"vr-1": {"id": "rec-1"}}})
    with_records = await stamp.reviewed(name, ToolExecution(status="ok", content=FRESH, events=(cited,)))
    assert stamp.provenance(name, with_records).readers == "principals"


# --- the answer's label, from the run's journal ---------------------------------------------------------------------


DIGEST = "sha256:" + "a" * 64


def _event(seq: int, event_type: str, data: dict[str, JsonValue]) -> JournalEvent:
    return JournalEvent(
        org_id="o", session_id="s", stream_id="s", seq=seq, run_id="run-1", type=event_type,
        critical=not event_type.startswith("x."), ts="2026-12-10T00:00:00Z", writer="worker", data=data,
    )


async def _label(*calls: tuple[str, JsonValue], cited: dict[str, JsonValue] | None = None, stamped: bool = True) -> object:
    """The own-work label of a run whose one model turn made ``calls`` (name, answer; each ok), then journaled
    ``cited``. Each outcome is journaled as the run's port does it: reviewed, then stamped (``stamped``) or, for an older
    Node that keeps no provenance records, replayed from the outcome's own labels."""
    rules = {name: platform_rule(name, _tool_id(name) if name.startswith("artifacts") else "") for name, _ in calls}
    stamp = ProvenanceStamp(rules, journal=stamped, sources_of=call_provenance, review=with_save_review(None))
    events = [
        _event(1, "turn.started", {"turn": 1}),
        _event(2, "model.response", {
            "messageRef": {"ref": "cas/m", "hash": DIGEST, "size": 1},
            "toolCalls": [{"callId": f"c{i}", "modelName": n, "argsDigest": DIGEST} for i, (n, _) in enumerate(calls)],
            "usage": {"inputTokens": 1, "outputTokens": 1}, "provider": "p", "transport": "t",
        }),
    ]
    for i, (name, content) in enumerate(calls):
        invocation = invocation_id(1, i)
        execution = await stamp.reviewed(name, _ok(content))
        execution = stamp.stamp(name, "", invocation, execution)
        outcome: dict[str, JsonValue] = {"invocationId": invocation, "status": "ok", "labels": outcome_labels(execution)}
        events.append(_event(len(events) + 1, "tool.outcome", outcome))
        events.extend(_event(len(events) + 1, e.type, e.data) for e in execution.events)
    if cited is not None:
        events.append(_event(len(events) + 1, "x.pipeshub.citations.recorded", cited))
    return own_work_label(events, "run-1")


@pytest.mark.parametrize("stamped", [True, False])
@pytest.mark.parametrize("name", SAVES)
async def test_a_run_that_only_made_a_new_file_has_a_complete_empty_label(name: str, stamped: bool) -> None:
    assert await _label((name, FRESH), stamped=stamped) == label_of(())


@pytest.mark.parametrize("stamped", [True, False])
@pytest.mark.parametrize("receipt", [BUMPED, MATCHED])
async def test_a_save_over_an_existing_artifact_stays_unknown(receipt: str, stamped: bool) -> None:
    # Its receipt says whether the bytes match what an earlier run stored, content this run never read.
    assert await _label(("artifacts__save_artifact", receipt), stamped=stamped) == unknown_label()


@pytest.mark.parametrize("name", SAVES)
async def test_a_new_file_saved_from_a_search_is_labelled_with_the_records_it_read(name: str) -> None:
    label = await _label(("knowledgegraph__search", "{}"), (name, FRESH), cited={"records": {"vr-1": {"id": "rec-1"}}})
    assert label == label_of({LabelSource("indexed", record_id="rec-1")})


@pytest.mark.parametrize("name", SAVES)
async def test_a_new_file_saved_after_an_unknown_read_stays_unknown(name: str) -> None:
    assert await _label(("jira__get_issue", "{}"), (name, FRESH)) == unknown_label()


@pytest.mark.parametrize("name", OTHER_RUNS)
async def test_a_run_that_only_updated_or_promoted_a_file_stays_unknown(name: str) -> None:
    # The receipt names an artifact an earlier run may have written from content this run never read.
    assert await _label((name, FRESH)) == unknown_label()
